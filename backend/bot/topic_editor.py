"""Apply topic edits in place: permissions, Telegram edit, revisions, archive.

Planning happens outside the per-chat lock. The final compare-and-swap,
Telegram call and database commit happen while holding the same per-chat lock
used by the topic publisher, so two edits cannot silently overwrite each other.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional

from aiogram.enums import ParseMode
from aiogram.types import LinkPreviewOptions
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from assistant_tools.history import _fts_upsert, normalize_text
from assistant_tools.topic_editing import (
    TopicEditError,
    plan_topic_edit,
)
from bot.topic_scheduler import _chat_lock, format_topic_message
from config import settings
from database import SessionLocal
from models import ChatMessage, Topic, TopicRevision, chat_id_variants

log = logging.getLogger("persona.topic_editor")


def _utcnow() -> datetime:
    return datetime.utcnow()


def _normalize_member_status(member: Any) -> str:
    raw = getattr(member, "status", "") or ""
    raw = getattr(raw, "value", raw)
    status = str(raw).lower()
    if status.endswith(".administrator"):
        status = "administrator"
    elif status.endswith(".creator"):
        status = "creator"
    elif status.endswith(".member"):
        status = "member"
    return status


async def user_can_edit_topic(
    topic: Dict[str, Any],
    *,
    user_id: int,
    chat_id: int,
    bot: Any,
) -> bool:
    """Requester/admin policy, configurable to allow all group members."""
    if getattr(settings, "topic_editing_allow_all_members", False):
        return True
    requester = topic.get("requested_by_user_id")
    if requester is not None:
        try:
            if int(requester) == int(user_id):
                return True
        except (TypeError, ValueError):
            pass
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except Exception as exc:
        log.info("could not verify topic editor admin status: %s", exc)
        return False
    return _normalize_member_status(member) in {"administrator", "creator"}


def _render_topic(title: Optional[str], content: Optional[str]) -> str:
    return format_topic_message({"title": title or "", "content": content or ""})


def _archive_edited_topic(
    session: Session,
    *,
    topic: Topic,
    title: str,
    content: str,
    edited_at: datetime,
) -> None:
    if topic.telegram_message_id is None:
        return
    row = session.scalar(
        select(ChatMessage).where(
            ChatMessage.message_id == int(topic.telegram_message_id),
            ChatMessage.chat_id.in_(chat_id_variants(int(topic.chat_id))),
        )
    )
    if row is None:
        return
    plain = f"{title}\n\n{content}" if title else content
    row.text = plain
    row.normalized_text = normalize_text(plain)
    row.is_edited = True
    row.edited_at = edited_at
    row.updated_at = edited_at
    session.flush()
    try:
        _fts_upsert(session, row.id, row.normalized_text)
    except Exception:
        log.debug("archive FTS update skipped for topic %s", topic.id, exc_info=True)


async def _send_topic_edit(
    bot: Any,
    *,
    chat_id: int,
    message_id: int,
    title: str,
    content: str,
) -> Dict[str, Any]:
    """Return {"ok": bool, "not_modified": bool, "error": str|None}."""
    try:
        await bot.edit_message_text(
            chat_id=int(chat_id),
            message_id=int(message_id),
            text=_render_topic(title, content),
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return {"ok": True, "not_modified": False, "error": None}
    except Exception as exc:
        text = str(exc).lower()
        if "message is not modified" in text:
            return {"ok": True, "not_modified": True, "error": None}
        return {"ok": False, "not_modified": False, "error": str(exc)[:2000]}


def _mark_revision_failed(
    session: Session, revision: TopicRevision, error: Optional[str]
) -> None:
    """Keep the failed audit row but release its reserved edit version."""
    revision.status = "failed"
    revision.error = (error or "edit failed")[:2000]
    revision.applied_at = None
    if revision.id is not None and int(revision.edit_version) > 0:
        # Positive versions are reserved for pending/applied rows (enforced by
        # a unique constraint); negative ids keep failures unique and allow a
        # retry to reserve the same next version.
        revision.edit_version = -abs(int(revision.id))
    session.flush()


def _finalize_revision(
    session: Session,
    revision: TopicRevision,
    *,
    expected_version: int,
) -> bool:
    topic = session.get(Topic, revision.topic_id)
    if topic is None or int(topic.edit_version or 0) != int(expected_version):
        _mark_revision_failed(
            session, revision, "topic changed before the edit was committed"
        )
        session.commit()
        return False
    now = _utcnow()
    topic.title = revision.new_title
    topic.content = revision.new_content
    topic.edit_version = int(expected_version) + 1
    topic.updated_at = now
    revision.status = "applied"
    revision.error = None
    revision.applied_at = now
    session.flush()
    try:
        _archive_edited_topic(
            session,
            topic=topic,
            title=revision.new_title or "",
            content=revision.new_content or "",
            edited_at=now,
        )
    except Exception:
        log.exception("could not sync edited topic %s into chat archive", topic.id)
    session.commit()
    return True


async def _recover_pending_for_topic_locked(
    session: Session,
    *,
    topic_id: int,
    bot: Any,
) -> None:
    pending = list(
        session.scalars(
            select(TopicRevision)
            .where(
                TopicRevision.topic_id == int(topic_id),
                TopicRevision.status == "pending",
            )
            .order_by(TopicRevision.id.asc())
        ).all()
    )
    for revision in pending:
        topic = session.get(Topic, int(topic_id))
        if (
            topic is None
            or topic.telegram_message_id is None
            or int(topic.edit_version or 0) != int(revision.edit_version) - 1
        ):
            _mark_revision_failed(session, revision, "stale pending edit")
            session.commit()
            continue
        result = await _send_topic_edit(
            bot,
            chat_id=int(topic.chat_id),
            message_id=int(topic.telegram_message_id),
            title=revision.new_title or "",
            content=revision.new_content or "",
        )
        if not result["ok"]:
            _mark_revision_failed(session, revision, result["error"])
            session.commit()
            continue
        if not _finalize_revision(
            session, revision, expected_version=int(revision.edit_version) - 1
        ):
            continue
        log.info(
            "recovered pending topic edit topic=%s revision=%s not_modified=%s",
            topic_id,
            revision.id,
            result["not_modified"],
        )


async def recover_pending_topic_edits(*, bot: Any = None) -> int:
    """Finish edits left pending by a crash between Telegram and DB commit."""
    if bot is None:
        return 0
    session = SessionLocal()
    try:
        topic_ids = list(
            session.scalars(
                select(TopicRevision.topic_id)
                .where(TopicRevision.status == "pending")
                .distinct()
            ).all()
        )
    finally:
        session.close()
    recovered = 0
    for topic_id in topic_ids:
        session = SessionLocal()
        try:
            topic = session.get(Topic, int(topic_id))
            if topic is None:
                continue
            async with _chat_lock(int(topic.chat_id)):
                session.expire_all()
                await _recover_pending_for_topic_locked(
                    session, topic_id=int(topic_id), bot=bot
                )
            recovered += 1
        except Exception:
            log.exception("pending topic edit recovery failed for topic %s", topic_id)
        finally:
            session.close()
    return recovered


async def edit_topic(
    *,
    topic_id: int,
    instruction: str,
    language: str,
    editor_user_id: Optional[int],
    editor_username: Optional[str],
    bot: Any,
    client: Any = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Plan and apply one in-place topic edit.

    Returns a result dict with status:
    applied | clarify | changed | not_found | not_editable | telegram_error.
    """
    session, owned = (db, False) if db is not None else (SessionLocal(), True)
    try:
        topic = session.get(Topic, int(topic_id))
        if topic is None:
            return {"status": "not_found", "success": False}
        snapshot_version = int(topic.edit_version or 0)
        snapshot_title = topic.title or ""
        snapshot_content = topic.content or ""
        chat_id = int(topic.chat_id)
        previous_titles = list(
            session.scalars(
                select(Topic.title)
                .where(
                    Topic.chat_id.in_(chat_id_variants(chat_id)),
                    Topic.id != topic.id,
                    Topic.title.is_not(None),
                )
                .order_by(Topic.id.desc())
                .limit(30)
            ).all()
        )
        message_id = topic.telegram_message_id
        if message_id is None or topic.status not in {
            "published",
            "pinning",
            "pinned",
            "pin_failed",
        }:
            return {"status": "not_editable", "success": False, "error": "message not published"}
    finally:
        if owned:
            session.close()

    # LLM/tool work happens outside the chat lock and without an open write tx.
    try:
        plan = await plan_topic_edit(
            instruction,
            title=snapshot_title,
            content=snapshot_content,
            language=language,
            previous_titles=previous_titles,
            client=client,
        )
    except TopicEditError as exc:
        log.warning("topic edit planning failed for topic %s: %s", topic_id, exc)
        return {"status": "error", "success": False, "error": str(exc)[:500]}
    if plan.status == "clarify":
        return {
            "status": "clarify",
            "success": True,
            "clarification": plan.clarification,
        }

    session = db if db is not None else SessionLocal()
    try:
        async with _chat_lock(chat_id):
            # Finish a crash-interrupted edit before comparing versions.
            await _recover_pending_for_topic_locked(
                session, topic_id=topic_id, bot=bot
            )
            session.expire_all()
            topic = session.get(Topic, int(topic_id))
            if topic is None or topic.telegram_message_id is None:
                return {"status": "not_editable", "success": False}
            current_version = int(topic.edit_version or 0)
            if (
                current_version != snapshot_version
                or (topic.title or "") != snapshot_title
                or (topic.content or "") != snapshot_content
            ):
                return {
                    "status": "changed",
                    "success": False,
                    "error": "topic changed while the edit was being planned",
                }

            revision = TopicRevision(
                topic_id=int(topic.id),
                edit_version=current_version + 1,
                editor_user_id=editor_user_id,
                editor_username=editor_username,
                instruction=instruction,
                old_title=snapshot_title,
                old_content=snapshot_content,
                new_title=plan.title,
                new_content=plan.content,
                status="pending",
            )
            session.add(revision)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return {"status": "changed", "success": False}
            session.refresh(revision)
            result = await _send_topic_edit(
                bot,
                chat_id=int(topic.chat_id),
                message_id=int(topic.telegram_message_id),
                title=plan.title or "",
                content=plan.content or "",
            )
            if not result["ok"]:
                _mark_revision_failed(session, revision, result["error"])
                session.commit()
                log.warning(
                    "Telegram topic edit failed topic=%s revision=%s: %s",
                    topic_id,
                    revision.id,
                    result["error"],
                )
                return {
                    "status": "telegram_error",
                    "success": False,
                    "error": result["error"],
                }
            if not _finalize_revision(
                session, revision, expected_version=current_version
            ):
                return {"status": "changed", "success": False}
            log.info(
                "topic edit applied topic=%s revision=%s editor=%s not_modified=%s",
                topic_id,
                revision.id,
                editor_user_id,
                result["not_modified"],
            )
            return {
                "status": "applied",
                "success": True,
                "revision_id": revision.id,
                "edit_version": current_version + 1,
                "title": plan.title,
                "content": plan.content,
                "not_modified": result["not_modified"],
            }
    except Exception:
        session.rollback()
        raise
    finally:
        if db is None:
            session.close()


__all__ = [
    "edit_topic",
    "recover_pending_topic_edits",
    "user_can_edit_topic",
]
