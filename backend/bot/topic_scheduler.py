"""Daily topic scheduler, publishing/pinning workflow and on-demand requests.

Uses only the existing aiogram Bot client and Persona's SQLite database. State
transitions are persisted in the ``topics`` table, and all Telegram/LLM calls
happen outside database transactions.
"""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from aiogram.enums import ParseMode
from aiogram.types import LinkPreviewOptions
from sqlalchemy import select, update

from assistant_tools.common import error_result, success_result
from assistant_tools.topics import (
    MAX_GENERATION_ATTEMPTS,
    TopicGenerationError,
    claim_topic_status,
    create_topic_record,
    generate_topics,
    get_current_topic,
    get_or_create_scheduled_topic,
    get_topic,
    get_topic_history,
    list_topics_by_status,
    update_topic,
)
from bot.group_commands.topic_intent import TopicIntent, detect_topic_intent
from config import settings
from database import SessionLocal
from models import Topic

log = logging.getLogger("persona.topic_scheduler")

MAX_PUBLISH_ATTEMPTS = 3
MAX_GENERATION_TOTAL_ATTEMPTS = MAX_GENERATION_ATTEMPTS
RECOVERABLE_STATUSES = (
    "pending",
    "generation_failed",
    "generated",
    "publish_failed",
    "published",
    "pin_failed",
)

_chat_locks: Dict[int, asyncio.Lock] = {}


def _utcnow() -> datetime:
    return datetime.utcnow()


def _to_utc_naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _chat_lock(chat_id: int) -> asyncio.Lock:
    key = int(chat_id)
    lock = _chat_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _chat_locks[key] = lock
    return lock


def topic_timezone():
    name = str(getattr(settings, "topic_generation_timezone", "") or "Asia/Tehran").strip()
    try:
        return ZoneInfo(name or "Asia/Tehran")
    except Exception:
        log.warning("invalid TOPIC_GENERATION_TIMEZONE %r; falling back to Asia/Tehran", name)
        try:
            return ZoneInfo("Asia/Tehran")
        except Exception:
            return timezone(timedelta(hours=3, minutes=30))


def parse_topic_time(raw: Optional[str] = None) -> time:
    value = str(
        raw if raw is not None else getattr(settings, "topic_generation_time", "08:00")
    ).strip()
    if not value:
        value = "08:00"
    for fmt in ("%H:%M", "%H:%M:%S", "%H"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    log.warning("invalid TOPIC_GENERATION_TIME %r; falling back to 08:00", value)
    return time(8, 0)


def topic_local_now(now: Optional[datetime] = None) -> datetime:
    utc = _to_utc_naive(now) or _utcnow()
    return utc.replace(tzinfo=timezone.utc).astimezone(topic_timezone())


def scheduled_date_if_due(now: Optional[datetime] = None) -> Optional[str]:
    """Return today's local date when the configured daily time has arrived."""
    local = topic_local_now(now)
    target = parse_topic_time()
    if (local.hour, local.minute) >= (target.hour, target.minute):
        return local.date().isoformat()
    return None


def is_topic_due(now: Optional[datetime] = None) -> bool:
    return scheduled_date_if_due(now) is not None


def target_topic_chat_id() -> Optional[int]:
    configured = getattr(settings, "topic_generation_chat_id", None)
    if configured is None or configured == "":
        configured = getattr(settings, "persona_chat_id", None)
    if configured is None or configured == "":
        return None
    try:
        return int(configured)
    except (TypeError, ValueError):
        return None


def format_topic_message(topic: Dict[str, Any]) -> str:
    title = str(topic.get("title") or "").strip()
    content = str(topic.get("content") or "").strip()
    if title:
        return f"💬 <b>{html.escape(title)}</b>\n\n{html.escape(content)}"
    return html.escape(content)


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


async def _verify_pin_permissions(bot: Any, chat_id: int) -> Optional[str]:
    bot_id = getattr(bot, "id", None)
    if bot_id is None:
        try:
            me = await bot.get_me()
            bot_id = getattr(me, "id", None)
        except Exception as exc:
            return f"Could not determine bot's Telegram user id: {exc}"
    if bot_id is None:
        return "Could not determine bot's Telegram user id"
    try:
        member = await bot.get_chat_member(chat_id, bot_id)
    except Exception as exc:
        return f"Could not verify bot administrator permissions: {exc}"
    status = _normalize_member_status(member)
    if status not in {"administrator", "creator"}:
        return "Bot must be a group administrator to pin messages"
    if status == "administrator":
        can_pin = getattr(member, "can_pin_messages", None)
        if can_pin is False:
            return "Bot administrator lacks permission to pin messages"
    return None


async def _pin_topic_row(
    topic_id: int,
    *,
    bot: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    if not claim_topic_status(
        topic_id,
        ["published", "pin_failed"],
        "pinning",
        increment_field="pin_attempts",
        db=db,
    ):
        row = get_topic(topic_id, db=db)
        return success_result(
            topic=row,
            skipped=True,
            pinned=bool(row and row.get("status") == "pinned"),
        )
    row = get_topic(topic_id, db=db)
    if row is None:
        return error_result("Topic not found")
    message_id = row.get("telegram_message_id")
    if message_id is None:
        updated = update_topic(
            topic_id,
            status="pin_failed",
            pin_error="No Telegram message id recorded for pinning",
            db=db,
        )
        return error_result(
            "No Telegram message id recorded for pinning", topic=updated
        )
    if bot is None:
        from bot.bot import get_bot

        bot = get_bot()
    permission_error = await _verify_pin_permissions(bot, int(row["chat_id"]))
    if permission_error:
        updated = update_topic(
            topic_id, status="pin_failed", pin_error=permission_error[:2000], db=db
        )
        return error_result(
            permission_error, topic=updated, pin_error=permission_error
        )
    try:
        await bot.pin_chat_message(
            chat_id=int(row["chat_id"]),
            message_id=int(message_id),
            disable_notification=True,
        )
    except Exception as exc:
        err = f"pinChatMessage failed: {exc}"[:2000]
        updated = update_topic(
            topic_id, status="pin_failed", pin_error=err, db=db
        )
        return error_result("Could not pin topic message", topic=updated, pin_error=err)
    updated = update_topic(
        topic_id,
        status="pinned",
        pinned_at=_utcnow(),
        pin_error=None,
        db=db,
    )
    return success_result(topic=updated, pinned=True, pin_success=True)


async def _publish_topic_row(
    topic_id: int,
    *,
    bot: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    if not claim_topic_status(
        topic_id,
        ["generated", "publish_failed"],
        "publishing",
        increment_field="publish_attempts",
        db=db,
    ):
        row = get_topic(topic_id, db=db)
        return success_result(
            topic=row,
            skipped=True,
            published=bool(row and row.get("telegram_message_id") is not None),
        )
    row = get_topic(topic_id, db=db)
    if row is None:
        return error_result("Topic not found")
    if not str(row.get("content") or "").strip():
        updated = update_topic(
            topic_id,
            status="publish_failed",
            publish_error="Topic has no content to publish",
            db=db,
        )
        return error_result("Topic has no content to publish", topic=updated)
    if bot is None:
        from bot.bot import get_bot

        bot = get_bot()
    text = format_topic_message(row)
    try:
        sent = await bot.send_message(
            chat_id=int(row["chat_id"]),
            text=text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception as exc:
        err = f"sendMessage failed: {exc}"[:2000]
        updated = update_topic(
            topic_id, status="publish_failed", publish_error=err, db=db
        )
        return error_result("Could not publish topic message", topic=updated, publish_error=err)
    message_id = getattr(sent, "message_id", None)
    if message_id is None:
        err = "Telegram sendMessage returned no message_id"
        updated = update_topic(
            topic_id, status="publish_failed", publish_error=err, db=db
        )
        return error_result(err, topic=updated, publish_error=err)
    updated = update_topic(
        topic_id,
        status="published",
        telegram_message_id=int(message_id),
        published_at=_utcnow(),
        publish_error=None,
        db=db,
    )
    return success_result(topic=updated, published=True, message_id=int(message_id))


def recover_stale_topics(
    *,
    now: Optional[datetime] = None,
    stale_after_sec: float = 600.0,
    db: Any = None,
) -> Dict[str, Any]:
    """Recover rows left in transient states after a crash/restart."""
    current = _to_utc_naive(now) or _utcnow()
    cutoff = current - timedelta(seconds=max(0.0, float(stale_after_sec or 0.0)))
    own = db is None
    session = db or SessionLocal()
    recovered = {"generating_to_pending": 0, "publishing_to_published": 0,
                 "publishing_to_publish_failed": 0, "pinning_to_published": 0}
    try:
        generating_ids = list(
            session.scalars(
                select(Topic.id).where(
                    Topic.status == "generating", Topic.updated_at <= cutoff
                )
            ).all()
        )
        if generating_ids:
            res = session.execute(
                update(Topic)
                .where(Topic.id.in_(generating_ids), Topic.status == "generating")
                .values(status="pending", updated_at=current)
            )
            recovered["generating_to_pending"] = int(res.rowcount or 0)

        publishing_rows = list(
            session.scalars(
                select(Topic).where(
                    Topic.status == "publishing", Topic.updated_at <= cutoff
                )
            ).all()
        )
        for row in publishing_rows:
            if row.telegram_message_id is not None:
                row.status = "published"
                recovered["publishing_to_published"] += 1
            else:
                row.status = "publish_failed"
                row.publish_error = (
                    "Publication was interrupted by a restart; retrying safely."
                )
                recovered["publishing_to_publish_failed"] += 1
            row.updated_at = current

        pinning_rows = list(
            session.scalars(
                select(Topic).where(
                    Topic.status == "pinning", Topic.updated_at <= cutoff
                )
            ).all()
        )
        for row in pinning_rows:
            row.status = "published"
            row.updated_at = current
            recovered["pinning_to_published"] += 1
        session.commit()
        return success_result(now=current, stale_after_sec=stale_after_sec, recovered=recovered)
    except Exception:
        session.rollback()
        log.exception("recover_stale_topics failed")
        return error_result("Could not recover stale topic rows")
    finally:
        if own:
            session.close()


async def process_topic_by_id(
    topic_id: int,
    *,
    bot: Any = None,
    client: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    """Advance one persisted topic through generate -> publish -> pin as far as safe."""
    row = get_topic(topic_id, db=db)
    if row is None:
        return error_result("Topic not found", topic_id=topic_id)

    if row["status"] == "pinned":
        return success_result(
            topic=row, published=True, pinned=True, pin_success=True, skipped=True
        )

    if row["status"] in {"pending", "generation_failed"}:
        if int(row.get("generation_attempts") or 0) >= MAX_GENERATION_TOTAL_ATTEMPTS:
            return error_result(
                "Topic generation failed after maximum attempts",
                topic=row,
                generation_failed=True,
            )
        if not claim_topic_status(
            topic_id,
            ["pending", "generation_failed"],
            "generating",
            increment_field="generation_attempts",
            db=db,
        ):
            row = get_topic(topic_id, db=db)
            return success_result(topic=row, skipped=True)
        row = get_topic(topic_id, db=db)
        requested_subject = str(row.get("requested_subject") or "") if row else ""
        additional = str(row.get("request_instructions") or "") if row else ""
        change_requested = bool(row.get("change_requested")) if row else False
        history = get_topic_history(db=db)
        if change_requested and row is not None:
            current = get_current_topic(int(row["chat_id"]), db=db)
            if current is not None:
                if not any(h.get("id") == current.get("id") for h in history):
                    history.insert(0, current)
                avoid_text = (
                    "The user asked to change the current topic. Generate a genuinely "
                    "different idea from the currently published topic.\n"
                    f"Current topic title: {current.get('title') or ''}\n"
                    f"Current topic content: {str(current.get('content') or '')[:800]}"
                )
                additional = "\n".join(part for part in (additional, avoid_text) if part)
        try:
            candidates = await generate_topics(
                number=1,
                requested_topic=requested_subject,
                additional_instructions=additional,
                history=history,
                client=client,
                db=db,
            )
            candidate = candidates[0]
            updated = update_topic(
                topic_id,
                title=candidate["title"],
                content=candidate["content"],
                category=candidate.get("category"),
                status="generated",
                generation_error=None,
                db=db,
            )
            row = updated
        except TopicGenerationError as exc:
            try:
                updated = update_topic(
                    topic_id,
                    status="generation_failed",
                    generation_error=str(exc)[:2000],
                    db=db,
                )
            except Exception:
                updated = get_topic(topic_id, db=db)
            return error_result(
                f"Topic generation failed: {exc}",
                topic=updated,
                generation_failed=True,
            )
        except Exception as exc:
            log.exception("topic generation failed unexpectedly")
            try:
                updated = update_topic(
                    topic_id,
                    status="generation_failed",
                    generation_error=f"{type(exc).__name__}: {exc}"[:2000],
                    db=db,
                )
            except Exception:
                updated = get_topic(topic_id, db=db)
            return error_result(
                f"Topic generation failed: {exc}",
                topic=updated,
                generation_failed=True,
            )

    row = get_topic(topic_id, db=db)
    if row is None:
        return error_result("Topic not found", topic_id=topic_id)

    if row["status"] in {"generated", "publish_failed"}:
        if int(row.get("publish_attempts") or 0) >= MAX_PUBLISH_ATTEMPTS:
            return error_result(
                "Topic publication failed after maximum attempts",
                topic=row,
                published=False,
            )
        published = await _publish_topic_row(topic_id, bot=bot, db=db)
        row = published.get("topic") or get_topic(topic_id, db=db)
        if not published.get("success"):
            return error_result(
                str(published.get("error") or "Could not publish topic message"),
                topic=row,
                published=False,
                publish_error=(row or {}).get("publish_error"),
            )
        if not published.get("published") and not published.get("skipped"):
            return error_result(
                "Topic was not published", topic=row, published=False
            )

    row = get_topic(topic_id, db=db)
    if row is not None and row["status"] in {"published", "pin_failed"}:
        pinned = await _pin_topic_row(topic_id, bot=bot, db=db)
        row = pinned.get("topic") or get_topic(topic_id, db=db)
        return success_result(
            topic=row,
            published=bool(row and row.get("telegram_message_id") is not None),
            pinned=bool(row and row.get("status") == "pinned"),
            pin_success=bool(pinned.get("success")),
            pin_error=(row or {}).get("pin_error"),
            error=None if pinned.get("success") else pinned.get("error"),
        )

    row = get_topic(topic_id, db=db)
    return success_result(
        topic=row,
        published=bool(row and row.get("telegram_message_id") is not None),
        pinned=bool(row and row.get("status") == "pinned"),
        skipped=True,
    )


async def process_due_topics(
    now: Optional[datetime] = None,
    *,
    bot: Any = None,
    client: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    """One scheduler tick: create today's row if due and process retries."""
    tick_now = _to_utc_naive(now) or _utcnow()
    recovery = recover_stale_topics(now=tick_now, stale_after_sec=600.0, db=db)
    results: List[Dict[str, Any]] = []
    scheduled_date: Optional[str] = None
    scheduled_chat = target_topic_chat_id()
    scheduled_created = False

    due_date = scheduled_date_if_due(tick_now)
    scheduled_row: Optional[Dict[str, Any]] = None
    if due_date:
        scheduled_date = due_date
        if scheduled_chat is None:
            log.warning("topic scheduler skipped: no TOPIC_GENERATION_CHAT_ID / PERSONA_CHAT_ID")
        else:
            try:
                scheduled_row, created = get_or_create_scheduled_topic(
                    scheduled_chat, due_date, db=db
                )
                scheduled_created = bool(created)
            except Exception:
                log.exception("could not create scheduled topic row for %s", due_date)
                scheduled_row = None

    pending_ids: List[int] = []
    seen_ids = set()
    if scheduled_row is not None:
        pending_ids.append(scheduled_row["id"])
        seen_ids.add(scheduled_row["id"])

    try:
        recoverable_rows = list_topics_by_status(RECOVERABLE_STATUSES, limit=100, db=db)
    except Exception:
        log.exception("could not list recoverable topics")
        recoverable_rows = []
    for row in recoverable_rows:
        if row["id"] not in seen_ids:
            pending_ids.append(row["id"])
            seen_ids.add(row["id"])

    for topic_id in pending_ids:
        row = get_topic(topic_id, db=db)
        if row is None:
            continue
        if row["status"] == "pinned":
            continue
        async with _chat_lock(int(row["chat_id"])):
            try:
                result = await process_topic_by_id(
                    topic_id, bot=bot, client=client, db=db
                )
            except Exception as exc:
                log.exception("topic workflow failed for topic %s", topic_id)
                result = error_result(
                    f"Topic workflow failed: {exc}", topic_id=topic_id
                )
        results.append(result)

    return success_result(
        now=tick_now,
        scheduled_date=scheduled_date,
        scheduled_chat_id=scheduled_chat,
        scheduled_created=scheduled_created,
        recovery=recovery.get("recovered") if isinstance(recovery, dict) else None,
        processed=len(results),
        results=results,
    )


async def request_topic_on_demand(
    intent: TopicIntent,
    *,
    chat_id: int,
    requested_by_user_id: Optional[int] = None,
    bot: Any = None,
    client: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    """Generate + publish + pin one user-requested topic, serialized per chat."""
    instructions_parts = []
    if str(intent.additional_instructions or "").strip():
        instructions_parts.append(str(intent.additional_instructions).strip())
    if intent.language == "fa":
        instructions_parts.append("Write the title and content in Persian (فارسی).")
    elif intent.language == "en":
        instructions_parts.append("Write the title and content in English.")
    request_instructions = "\n".join(instructions_parts) or None
    async with _chat_lock(int(chat_id)):
        row = create_topic_record(
            int(chat_id),
            source="user_requested",
            requested_by_user_id=requested_by_user_id,
            requested_subject=intent.requested_topic or None,
            request_instructions=request_instructions,
            change_requested=intent.kind == "change",
            db=db,
        )
        result = await process_topic_by_id(
            row["id"], bot=bot, client=client, db=db
        )
        result["intent_kind"] = intent.kind
        result["requested_topic"] = intent.requested_topic
        return result


async def generate_topic_tool(
    chat_id: int,
    request: str = "",
    *,
    change_topic: bool = False,
    requested_by_user_id: Optional[int] = None,
    bot: Any = None,
    client: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    """Agent/MCP-friendly wrapper for an on-demand topic request."""
    intent = detect_topic_intent(request) if request else None
    if intent is None:
        intent = TopicIntent(
            kind="change" if change_topic else "general",
            requested_topic="",
            additional_instructions="",
            language="fa",
        )
    elif change_topic and intent.kind != "change":
        intent = TopicIntent(
            kind="change",
            requested_topic=intent.requested_topic,
            additional_instructions=intent.additional_instructions,
            language=intent.language,
        )
    return await request_topic_on_demand(
        intent,
        chat_id=int(chat_id),
        requested_by_user_id=requested_by_user_id,
        bot=bot,
        client=client,
        db=db,
    )


async def run_topic_scheduler() -> None:
    """Background loop started with the FastAPI lifespan."""
    try:
        recover_stale_topics(now=_utcnow(), stale_after_sec=0.0)
    except Exception:  # pragma: no cover
        log.exception("startup topic recovery failed")
    interval = max(5.0, float(getattr(settings, "topic_generation_poll_interval_sec", 30.0) or 30.0))
    while True:
        try:
            await process_due_topics()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            log.exception("topic scheduler tick failed")
        await asyncio.sleep(interval)


__all__ = [
    "format_topic_message",
    "generate_topic_tool",
    "is_topic_due",
    "parse_topic_time",
    "process_due_topics",
    "process_topic_by_id",
    "recover_stale_topics",
    "request_topic_on_demand",
    "run_topic_scheduler",
    "scheduled_date_if_due",
    "target_topic_chat_id",
    "topic_local_now",
    "topic_timezone",
]
