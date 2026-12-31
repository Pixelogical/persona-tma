"""Message archiving, chat-history search, pinned messages and member context.

All storage is Persona's own SQLite database.  Telegram Bot API has no
endpoint for fetching arbitrary historical group messages or listing old pins;
these tools operate only on messages/pins Persona has observed and stored.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from assistant_tools.common import (
    ToolError,
    datetime_to_iso,
    error_result,
    parse_datetime,
    success_result,
    validate_chat_access,
    validate_limit,
    validate_message_id,
    validate_offset,
)
from assistant_tools.textnorm import fts_query, normalize_text, tokens as text_tokens
from database import SessionLocal
from models import ChatMessage, PinnedMessage, User, chat_id_variants

log = logging.getLogger("persona.assistant.history")

_FTS_TABLE = "chat_messages_fts"


def _utcnow() -> datetime:
    return datetime.utcnow()


def _to_utc_naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _session_scope(db: Optional[Session]):
    if db is not None:
        return db, False
    return SessionLocal(), True


def _has_fts(db: Session) -> bool:
    try:
        row = db.execute(
            text(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"
            ),
            {"n": _FTS_TABLE},
        ).first()
        return row is not None
    except Exception:
        return False


def _fts_delete(db: Session, row_id: int) -> None:
    if not _has_fts(db):
        return
    try:
        db.execute(text("DELETE FROM chat_messages_fts WHERE rowid = :rid"), {"rid": row_id})
    except OperationalError:
        pass


def _fts_upsert(db: Session, row_id: int, normalized: Optional[str]) -> None:
    if not _has_fts(db):
        return
    try:
        db.execute(text("DELETE FROM chat_messages_fts WHERE rowid = :rid"), {"rid": row_id})
        if normalized:
            db.execute(
                text(
                    "INSERT INTO chat_messages_fts(rowid, normalized_text) VALUES (:rid, :txt)"
                ),
                {"rid": row_id, "txt": normalized},
            )
    except OperationalError:
        pass


def _message_to_dict(msg: ChatMessage) -> Dict[str, Any]:
    return {
        "id": msg.id,
        "message_id": msg.message_id,
        "chat_id": msg.chat_id,
        "sender_id": msg.sender_id,
        "sender_username": msg.sender_username,
        "sender_display_name": msg.sender_display_name,
        "sender": {
            "id": msg.sender_id,
            "username": msg.sender_username,
            "display_name": msg.sender_display_name,
        },
        "text": msg.text,
        "message_type": msg.message_type,
        "timestamp": datetime_to_iso(msg.timestamp),
        "reply_to_message_id": msg.reply_to_message_id,
        "is_edited": bool(msg.is_edited),
        "edited_at": datetime_to_iso(msg.edited_at),
        "is_deleted": bool(msg.is_deleted),
        "deleted_at": datetime_to_iso(msg.deleted_at),
        "is_forwarded": bool(msg.is_forwarded),
        "forward_from_id": msg.forward_from_id,
        "forward_from_name": msg.forward_from_name,
    }


def _pinned_to_dict(row: PinnedMessage) -> Dict[str, Any]:
    return {
        "id": row.id,
        "chat_id": row.chat_id,
        "message_id": row.message_id,
        "archived_message_id": row.archived_message_id,
        "sender_id": row.sender_id,
        "sender_username": row.sender_username,
        "sender_display_name": row.sender_display_name,
        "text": row.text,
        "pinned_at": datetime_to_iso(row.pinned_at),
        "pinned_by_id": row.pinned_by_id,
        "pinned_by_name": row.pinned_by_name,
        "is_pinned": bool(row.is_pinned),
        "status": "pinned" if row.is_pinned else "unpinned",
        "unpinned_at": datetime_to_iso(row.unpinned_at),
    }


def archive_message(
    chat_id: Any,
    message_id: Any,
    *,
    sender_id: Optional[int] = None,
    sender_username: Optional[str] = None,
    sender_display_name: Optional[str] = None,
    text: Optional[str] = None,
    message_type: str = "text",
    timestamp: Optional[datetime] = None,
    reply_to_message_id: Optional[int] = None,
    is_edited: bool = False,
    edited_at: Optional[datetime] = None,
    is_deleted: bool = False,
    deleted_at: Optional[datetime] = None,
    is_forwarded: bool = False,
    forward_from_id: Optional[int] = None,
    forward_from_name: Optional[str] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Insert or update one archived message, deduplicated by chat+message id."""
    try:
        chat_id_v = validate_chat_access(chat_id)
        message_id_v = validate_message_id(message_id)
        session, owned = _session_scope(db)
        try:
            row = session.scalar(
                select(ChatMessage).where(
                    ChatMessage.chat_id == chat_id_v,
                    ChatMessage.message_id == message_id_v,
                )
            )
            normalized = normalize_text(text) if text is not None else None
            ts = _to_utc_naive(timestamp) or _utcnow()
            edited_ts = _to_utc_naive(edited_at)
            deleted_ts = _to_utc_naive(deleted_at)
            if is_edited and edited_ts is None:
                edited_ts = _utcnow()
            if is_deleted and deleted_ts is None:
                deleted_ts = _utcnow()

            action = "inserted"
            if row is None:
                row = ChatMessage(
                    chat_id=chat_id_v,
                    message_id=message_id_v,
                    sender_id=sender_id,
                    sender_username=sender_username,
                    sender_display_name=sender_display_name,
                    text=text,
                    normalized_text=normalized,
                    message_type=(message_type or "text")[:32],
                    timestamp=ts,
                    reply_to_message_id=reply_to_message_id,
                    is_edited=bool(is_edited),
                    edited_at=edited_ts,
                    is_deleted=bool(is_deleted),
                    deleted_at=deleted_ts,
                    is_forwarded=bool(is_forwarded),
                    forward_from_id=forward_from_id,
                    forward_from_name=forward_from_name,
                )
                session.add(row)
                session.flush()
            else:
                changed = False
                updates = {
                    "sender_id": sender_id if sender_id is not None else row.sender_id,
                    "sender_username": sender_username if sender_username is not None else row.sender_username,
                    "sender_display_name": sender_display_name if sender_display_name is not None else row.sender_display_name,
                    "text": text if text is not None else row.text,
                    "normalized_text": normalized if text is not None else row.normalized_text,
                    "message_type": (message_type or row.message_type)[:32],
                    "timestamp": ts if timestamp is not None else row.timestamp,
                    "reply_to_message_id": reply_to_message_id if reply_to_message_id is not None else row.reply_to_message_id,
                    "is_edited": bool(is_edited or row.is_edited),
                    "edited_at": edited_ts if edited_ts is not None else row.edited_at,
                    "is_deleted": bool(is_deleted or row.is_deleted),
                    "deleted_at": deleted_ts if deleted_ts is not None else row.deleted_at,
                    "is_forwarded": bool(is_forwarded or row.is_forwarded),
                    "forward_from_id": forward_from_id if forward_from_id is not None else row.forward_from_id,
                    "forward_from_name": forward_from_name if forward_from_name is not None else row.forward_from_name,
                }
                for key, value in updates.items():
                    if getattr(row, key) != value:
                        setattr(row, key, value)
                        changed = True
                if not changed:
                    action = "unchanged"
                else:
                    action = "updated"
                    row.updated_at = _utcnow()
                session.flush()
            _fts_upsert(session, row.id, row.normalized_text)
            session.commit()
            return success_result(
                action=action,
                message=_message_to_dict(row),
            )
        except Exception:
            session.rollback()
            raise
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("archive_message failed")
        return error_result("Could not archive message")


def _extract_message_fields(msg: Any, chat_id_override: Optional[int] = None) -> Dict[str, Any]:
    chat = getattr(msg, "chat", None)
    chat_id = chat_id_override if chat_id_override is not None else getattr(chat, "id", None)

    from_user = getattr(msg, "from_user", None)
    sender_id = getattr(from_user, "id", None) if from_user is not None else None
    username = getattr(from_user, "username", None) if from_user is not None else None
    if from_user is not None:
        display = getattr(from_user, "full_name", None)
        if not display:
            parts = [
                getattr(from_user, "first_name", "") or "",
                getattr(from_user, "last_name", "") or "",
            ]
            display = " ".join(p for p in parts if p).strip() or username
    else:
        display = getattr(msg, "author_signature", None)

    text_value = getattr(msg, "text", None)
    caption = getattr(msg, "caption", None)
    if text_value is not None:
        content = text_value
    elif caption is not None:
        content = caption
    else:
        content = None

    msg_date = _to_utc_naive(getattr(msg, "date", None))

    content_type = getattr(msg, "content_type", None)
    if content_type is not None:
        try:
            mtype = content_type.value if hasattr(content_type, "value") else str(content_type)
        except Exception:
            mtype = "other"
    else:
        mtype = "text" if content is not None else "other"
    if content_type is None or (content is not None and mtype == "text"):
        if getattr(msg, "pinned_message", None) is not None and content is None:
            mtype = "service_pin"
        elif content is not None:
            mtype = "text"
    if getattr(msg, "pinned_message", None) is not None and content is None:
        mtype = "service_pin"

    reply_to = getattr(msg, "reply_to_message", None)
    reply_to_id = getattr(reply_to, "message_id", None) if reply_to is not None else None

    is_forwarded = False
    forward_from_id = None
    forward_from_name = None
    origin = getattr(msg, "forward_origin", None)
    if origin is not None:
        is_forwarded = True
        sender_user = getattr(origin, "sender_user", None)
        sender_chat = getattr(origin, "chat", None)
        forward_from_id = getattr(sender_user, "id", None) or getattr(sender_chat, "id", None)
        forward_from_name = (
            getattr(sender_user, "full_name", None)
            or getattr(sender_chat, "title", None)
            or getattr(origin, "sender_user_name", None)
        )
    else:
        fwd_user = getattr(msg, "forward_from", None)
        fwd_chat = getattr(msg, "forward_from_chat", None)
        fwd_name = getattr(msg, "forward_sender_name", None)
        if fwd_user is not None or fwd_chat is not None or fwd_name:
            is_forwarded = True
            forward_from_id = getattr(fwd_user, "id", None) or getattr(fwd_chat, "id", None)
            forward_from_name = (
                getattr(fwd_user, "full_name", None)
                or getattr(fwd_chat, "title", None)
                or fwd_name
            )

    edit_date = _to_utc_naive(getattr(msg, "edit_date", None))
    return {
        "chat_id": chat_id,
        "message_id": getattr(msg, "message_id", None),
        "sender_id": sender_id,
        "sender_username": username,
        "sender_display_name": display,
        "text": content,
        "message_type": mtype,
        "timestamp": msg_date,
        "reply_to_message_id": reply_to_id,
        "is_edited": edit_date is not None,
        "edited_at": edit_date,
        "is_forwarded": is_forwarded,
        "forward_from_id": forward_from_id,
        "forward_from_name": forward_from_name,
    }


def archive_aiogram_message(
    message: Any,
    *,
    chat_id_override: Optional[int] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Archive an aiogram Message / Telegram Message-like object."""
    fields = _extract_message_fields(message, chat_id_override=chat_id_override)
    return archive_message(db=db, **fields)


def mark_message_deleted(
    chat_id: Any,
    message_id: Any,
    *,
    deleted_at: Optional[datetime] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Mark an archived message deleted when a deletion update is available."""
    try:
        chat_id_v = validate_chat_access(chat_id)
        message_id_v = validate_message_id(message_id)
        session, owned = _session_scope(db)
        try:
            row = session.scalar(
                select(ChatMessage).where(
                    ChatMessage.chat_id == chat_id_v,
                    ChatMessage.message_id == message_id_v,
                )
            )
            if row is None:
                return error_result(
                    "Message is not in Persona's archive",
                    chat_id=chat_id_v,
                    message_id=message_id_v,
                )
            row.is_deleted = True
            row.deleted_at = _to_utc_naive(deleted_at) or _utcnow()
            row.updated_at = _utcnow()
            session.commit()
            return success_result(message=_message_to_dict(row))
        except Exception:
            session.rollback()
            raise
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("mark_message_deleted failed")
        return error_result("Could not mark message deleted")


def record_pinned_message(
    chat_id: Any,
    message_id: Any,
    *,
    message_obj: Any = None,
    sender_id: Optional[int] = None,
    sender_username: Optional[str] = None,
    sender_display_name: Optional[str] = None,
    text: Optional[str] = None,
    pinned_at: Optional[datetime] = None,
    pinned_by_id: Optional[int] = None,
    pinned_by_name: Optional[str] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Persist a pin event once per (chat_id, message_id)."""
    try:
        chat_id_v = validate_chat_access(chat_id)
        message_id_v = validate_message_id(message_id)
        session, owned = _session_scope(db)
        try:
            archived = session.scalar(
                select(ChatMessage).where(
                    ChatMessage.chat_id == chat_id_v,
                    ChatMessage.message_id == message_id_v,
                )
            )
            if message_obj is not None:
                fields = _extract_message_fields(message_obj, chat_id_override=chat_id_v)
                res = archive_message(db=session, **fields)
                if not res.get("success"):
                    return res
                archived = session.scalar(
                    select(ChatMessage).where(
                        ChatMessage.chat_id == chat_id_v,
                        ChatMessage.message_id == message_id_v,
                    )
                )
            if archived is not None:
                sender_id = sender_id if sender_id is not None else archived.sender_id
                sender_username = sender_username if sender_username is not None else archived.sender_username
                sender_display_name = sender_display_name if sender_display_name is not None else archived.sender_display_name
                text = text if text is not None else archived.text

            row = session.scalar(
                select(PinnedMessage).where(
                    PinnedMessage.chat_id == chat_id_v,
                    PinnedMessage.message_id == message_id_v,
                )
            )
            pin_ts = _to_utc_naive(pinned_at) or _utcnow()
            action = "inserted"
            if row is None:
                row = PinnedMessage(
                    chat_id=chat_id_v,
                    message_id=message_id_v,
                    archived_message_id=archived.id if archived is not None else None,
                    sender_id=sender_id,
                    sender_username=sender_username,
                    sender_display_name=sender_display_name,
                    text=text,
                    pinned_at=pin_ts,
                    pinned_by_id=pinned_by_id,
                    pinned_by_name=pinned_by_name,
                    is_pinned=True,
                )
                session.add(row)
                session.flush()
            else:
                action = "updated"
                row.archived_message_id = archived.id if archived is not None else row.archived_message_id
                if sender_id is not None:
                    row.sender_id = sender_id
                if sender_username is not None:
                    row.sender_username = sender_username
                if sender_display_name is not None:
                    row.sender_display_name = sender_display_name
                if text is not None:
                    row.text = text
                if pinned_by_id is not None:
                    row.pinned_by_id = pinned_by_id
                if pinned_by_name is not None:
                    row.pinned_by_name = pinned_by_name
                if not row.is_pinned:
                    row.pinned_at = pin_ts
                elif pinned_at is not None:
                    row.pinned_at = pin_ts
                row.is_pinned = True
                row.unpinned_at = None
                row.updated_at = _utcnow()
                session.flush()
            session.commit()
            return success_result(action=action, pinned_message=_pinned_to_dict(row))
        except Exception:
            session.rollback()
            raise
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("record_pinned_message failed")
        return error_result("Could not record pinned message")


def record_unpinned_message(
    chat_id: Any,
    message_id: Any,
    *,
    unpinned_at: Optional[datetime] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Mark a known pinned-message record as unpinned (best effort)."""
    try:
        chat_id_v = validate_chat_access(chat_id)
        message_id_v = validate_message_id(message_id)
        session, owned = _session_scope(db)
        try:
            row = session.scalar(
                select(PinnedMessage).where(
                    PinnedMessage.chat_id == chat_id_v,
                    PinnedMessage.message_id == message_id_v,
                )
            )
            if row is None:
                row = PinnedMessage(
                    chat_id=chat_id_v,
                    message_id=message_id_v,
                    pinned_at=_to_utc_naive(unpinned_at) or _utcnow(),
                    is_pinned=False,
                    unpinned_at=_to_utc_naive(unpinned_at) or _utcnow(),
                )
                session.add(row)
                action = "inserted"
            else:
                row.is_pinned = False
                row.unpinned_at = _to_utc_naive(unpinned_at) or _utcnow()
                row.updated_at = _utcnow()
                action = "updated"
            session.flush()
            session.commit()
            return success_result(action=action, pinned_message=_pinned_to_dict(row))
        except Exception:
            session.rollback()
            raise
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("record_unpinned_message failed")
        return error_result("Could not record unpin event")


def get_all_pinned_messages(
    *,
    chat_id: Optional[Any] = None,
    include_unpinned: bool = True,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Return pinned-message records stored by Persona.

    This is not a complete historical pin list: Telegram Bot API does not
    expose old pins unless Persona observed the pin event or synced getChat.
    """
    try:
        session, owned = _session_scope(db)
        try:
            stmt = select(PinnedMessage)
            if chat_id is not None:
                chat_id_v = validate_chat_access(chat_id)
                stmt = stmt.where(PinnedMessage.chat_id.in_(chat_id_variants(chat_id_v)))
            if not include_unpinned:
                stmt = stmt.where(PinnedMessage.is_pinned.is_(True))
            rows = list(
                session.scalars(
                    stmt.order_by(PinnedMessage.pinned_at.desc(), PinnedMessage.id.desc())
                ).all()
            )
            pins = [_pinned_to_dict(row) for row in rows]
            return success_result(
                count=len(rows),
                pinned_messages=pins,
                results=pins,
                pins=pins,
                note=(
                    "Only pins observed by Persona (or synced via Bot API getChat) "
                    "are recorded. Telegram Bot API does not list all historical pins."
                ),
                limitations=[
                    "Bot API getChat exposes only the currently pinned message.",
                    "Historical pins are not recoverable unless Persona observed them.",
                ],
            )
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("get_all_pinned_messages failed")
        return error_result("Could not load pinned messages")


async def sync_current_pinned(
    chat_id: Any,
    *,
    bot: Any = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Best-effort `getChat` current pinned-message synchronization."""
    try:
        chat_id_v = validate_chat_access(chat_id)
        if bot is None:
            from bot.bot import get_bot

            bot = get_bot()
        chat = await bot.get_chat(chat_id_v)
        pinned = getattr(chat, "pinned_message", None)
        if pinned is None:
            return success_result(chat_id=chat_id_v, pinned_message_id=None, synced=False)
        result = record_pinned_message(
            chat_id_v,
            pinned.message_id,
            message_obj=pinned,
            pinned_at=_to_utc_naive(getattr(pinned, "date", None)) or _utcnow(),
            db=db,
        )
        if not result.get("success"):
            return result
        return success_result(
            chat_id=chat_id_v,
            pinned_message_id=pinned.message_id,
            synced=True,
            pinned_message=result["pinned_message"],
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception as exc:
        log.warning("sync_current_pinned failed: %s", exc)
        return error_result(f"Could not sync pinned message via getChat: {exc}")


def handle_archive_update(update: Any, *, db: Optional[Session] = None) -> Dict[str, Any]:
    """Archive message/edited_message/pin updates without consuming updates."""
    results: List[Dict[str, Any]] = []
    try:
        message = getattr(update, "message", None)
        edited = getattr(update, "edited_message", None)
        for msg in (message, edited):
            if msg is None:
                continue
            outer_chat = getattr(getattr(msg, "chat", None), "id", None)
            if outer_chat is None:
                continue
            # Pin service messages carry the pinned message inside .pinned_message.
            pinned = getattr(msg, "pinned_message", None)
            archived_outer = archive_aiogram_message(msg, db=db)
            results.append(archived_outer)
            if pinned is not None:
                pinner = getattr(msg, "from_user", None)
                pinner_id = getattr(pinner, "id", None) if pinner is not None else None
                pinner_name = getattr(pinner, "full_name", None) if pinner is not None else None
                res = record_pinned_message(
                    outer_chat,
                    pinned.message_id,
                    message_obj=pinned,
                    pinned_at=_to_utc_naive(getattr(msg, "date", None)) or _utcnow(),
                    pinned_by_id=pinner_id,
                    pinned_by_name=pinner_name,
                    db=db,
                )
                results.append(res)
            unpinned = getattr(msg, "unpinned_message", None)
            if unpinned is not None:
                results.append(
                    record_unpinned_message(
                        outer_chat,
                        unpinned.message_id,
                        unpinned_at=_to_utc_naive(getattr(msg, "date", None)) or _utcnow(),
                        db=db,
                    )
                )

        deleted = getattr(update, "deleted_business_messages", None)
        if deleted is not None:
            chat = getattr(deleted, "chat", None)
            cid = getattr(chat, "id", None)
            if cid is not None:
                for mid in getattr(deleted, "message_ids", []) or []:
                    results.append(mark_message_deleted(cid, mid, db=db))
        return success_result(processed=len(results), results=results)
    except Exception:
        log.exception("handle_archive_update failed")
        return error_result("Could not archive Telegram update")


def _snippet_row_to_dict(msg: ChatMessage) -> Dict[str, Any]:
    return _message_to_dict(msg)


def search_chat_history(
    *,
    chat_id: Optional[Any] = None,
    sender: Optional[str] = None,
    sender_id: Optional[Any] = None,
    query: Optional[str] = None,
    start_date: Optional[Any] = None,
    end_date: Optional[Any] = None,
    reply_to_message_id: Optional[Any] = None,
    message_type: Optional[str] = None,
    limit: Any = 20,
    offset: Any = 0,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Search Persona's archived messages (not Telegram's remote history)."""
    try:
        limit_v = validate_limit(limit, default=20)
        offset_v = validate_offset(offset)
        session, owned = _session_scope(db)
        try:
            conditions = []
            chat_variants: Optional[List[int]] = None
            if chat_id is not None:
                chat_id_v = validate_chat_access(chat_id)
                chat_variants = chat_id_variants(chat_id_v)
                conditions.append(ChatMessage.chat_id.in_(chat_variants))

            if sender_id is not None:
                if isinstance(sender_id, bool):
                    raise ToolError("'sender_id' must be an integer")
                try:
                    sid = int(sender_id)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ToolError("'sender_id' must be an integer") from exc
                conditions.append(ChatMessage.sender_id == sid)

            if sender is not None:
                s = str(sender).strip()
                if not s:
                    raise ToolError("'sender' must not be empty")
                uname = s.lstrip("@").lower()
                s_norm = normalize_text(uname)
                sender_matches = []
                if uname:
                    like_u = f"%{uname}%"
                    sender_matches.append(
                        func.lower(func.coalesce(ChatMessage.sender_username, "")).like(like_u)
                    )
                    sender_matches.append(
                        func.lower(func.coalesce(ChatMessage.sender_display_name, "")).like(like_u)
                    )
                if s_norm and s_norm != uname:
                    like_norm = f"%{s_norm}%"
                    sender_matches.append(
                        func.lower(func.coalesce(ChatMessage.sender_display_name, "")).like(like_norm)
                    )
                if uname.lstrip("-").isdigit():
                    try:
                        sender_matches.append(ChatMessage.sender_id == int(uname))
                    except ValueError:
                        pass
                conditions.append(or_(*sender_matches))

            parsed_start = None
            parsed_end = None
            if start_date is not None:
                parsed_start = parse_datetime(start_date, field="start_date")
                conditions.append(ChatMessage.timestamp >= parsed_start)
            if end_date is not None:
                parsed_end = parse_datetime(end_date, field="end_date", end_of_day=True)
                conditions.append(ChatMessage.timestamp <= parsed_end)

            if reply_to_message_id is not None:
                reply_v = validate_message_id(reply_to_message_id, "reply_to_message_id")
                conditions.append(ChatMessage.reply_to_message_id == reply_v)

            if message_type is not None:
                mt = str(message_type).strip().lower()
                if not mt:
                    raise ToolError("'message_type' must not be empty")
                conditions.append(func.lower(ChatMessage.message_type) == mt)

            if query is not None:
                q_text = str(query).strip()
                if not q_text:
                    raise ToolError("'query' must not be empty when provided")
                q_norm = normalize_text(q_text)
                q_tokens = text_tokens(q_text)
                if not q_norm:
                    raise ToolError("'query' has no searchable text")
                query_conditions = []
                fts_ids: List[int] = []
                if _has_fts(session):
                    try:
                        fts_expr = fts_query(q_text)
                        if fts_expr:
                            fts_rows = session.execute(
                                text(
                                    f"SELECT rowid FROM {_FTS_TABLE} "
                                    f"WHERE {_FTS_TABLE} MATCH :q"
                                ),
                                {"q": fts_expr},
                            ).fetchall()
                            fts_ids = [int(r[0]) for r in fts_rows]
                    except OperationalError:
                        fts_ids = []
                if fts_ids:
                    query_conditions.append(ChatMessage.id.in_(fts_ids))
                query_conditions.append(
                    ChatMessage.normalized_text.like(f"%{q_norm}%")
                )
                if not fts_ids and len(q_tokens) > 1:
                    # FTS unavailable: require all keywords as substrings.
                    token_likes = [
                        ChatMessage.normalized_text.like(f"%{tok}%") for tok in q_tokens
                    ]
                    query_conditions.append(and_(*token_likes))
                conditions.append(or_(*query_conditions))

            stmt = select(ChatMessage)
            if conditions:
                stmt = stmt.where(and_(*conditions))
            total_stmt = select(func.count()).select_from(ChatMessage)
            if conditions:
                total_stmt = total_stmt.where(and_(*conditions))
            total = int(session.scalar(total_stmt) or 0)
            rows = list(
                session.scalars(
                    stmt.order_by(ChatMessage.timestamp.desc(), ChatMessage.message_id.desc())
                    .offset(offset_v)
                    .limit(limit_v + 1)
                ).all()
            )
            has_more = len(rows) > limit_v
            rows = rows[:limit_v]
            results = [_snippet_row_to_dict(r) for r in rows]
            return success_result(
                count=len(results),
                total=total,
                has_more=has_more,
                limit=limit_v,
                offset=offset_v,
                results=results,
                note=(
                    "Search covers messages archived by Persona only; Telegram Bot API "
                    "cannot retrieve arbitrary historical group messages."
                ),
            )
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("search_chat_history failed")
        return error_result("Could not search chat history")


def get_message_context(
    chat_id: Any,
    message_id: Any,
    *,
    before: Any = 5,
    after: Any = 5,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Return a target message and surrounding messages in chronological order."""
    try:
        chat_id_v = validate_chat_access(chat_id)
        message_id_v = validate_message_id(message_id)
        before_v = validate_limit(before, default=5, name="before") if before is not None else 5
        after_v = validate_limit(after, default=5, name="after") if after is not None else 5
        if before_v > 50 or after_v > 50:
            # validate_limit clamps at 100; context is intentionally bounded.
            before_v = min(before_v, 50)
            after_v = min(after_v, 50)
        variants = chat_id_variants(chat_id_v)
        session, owned = _session_scope(db)
        try:
            target = session.scalar(
                select(ChatMessage).where(
                    ChatMessage.chat_id.in_(variants),
                    ChatMessage.message_id == message_id_v,
                )
            )
            if target is None:
                return error_result(
                    "Message not found in Persona's archive",
                    chat_id=chat_id_v,
                    message_id=message_id_v,
                )
            before_rows = list(
                session.scalars(
                    select(ChatMessage)
                    .where(
                        ChatMessage.chat_id.in_(variants),
                        ChatMessage.message_id < message_id_v,
                    )
                    .order_by(ChatMessage.message_id.desc())
                    .limit(before_v)
                ).all()
            )
            before_rows.reverse()
            after_rows = list(
                session.scalars(
                    select(ChatMessage)
                    .where(
                        ChatMessage.chat_id.in_(variants),
                        ChatMessage.message_id > message_id_v,
                    )
                    .order_by(ChatMessage.message_id.asc())
                    .limit(after_v)
                ).all()
            )
            all_rows = before_rows + [target] + after_rows
            return success_result(
                chat_id=chat_id_v,
                message_id=message_id_v,
                message=_message_to_dict(target),
                messages=[_message_to_dict(r) for r in all_rows],
                before_messages=[_message_to_dict(r) for r in before_rows],
                after_messages=[_message_to_dict(r) for r in after_rows],
            )
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("get_message_context failed")
        return error_result("Could not load message context")


def _coerce_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _parse_lookback_hours(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ToolError("'lookback_hours' must be a positive number")
    try:
        hours = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ToolError("'lookback_hours' must be a positive number") from exc
    if hours <= 0:
        raise ToolError("'lookback_hours' must be greater than 0")
    return hours


def get_discussion_context(
    chat_id: Any,
    message_id: Any,
    *,
    max_messages: Any = 50,
    include_reply_chain: Any = True,
    include_recent_messages: Any = True,
    lookback_hours: Any = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Retrieve archived discussion context relevant to a triggering message.

    Starts at the triggering message, follows Telegram ``reply_to_message_id``
    relationships (parents and nested replies), then fills remaining budget
    with nearby/topic-related recent archived messages.  Only Persona's local
    archive is read; no Bot API history method is called.  All results are
    chronological and deduplicated by original Telegram message id.
    """
    try:
        chat_id_v = validate_chat_access(chat_id)
        message_id_v = validate_message_id(message_id)
        max_v = validate_limit(max_messages, default=50, name="max_messages")
        include_chain = _coerce_bool(include_reply_chain, True)
        include_recent = _coerce_bool(include_recent_messages, True)
        lookback_v = _parse_lookback_hours(lookback_hours)
        variants = chat_id_variants(chat_id_v)
        session, owned = _session_scope(db)
        try:
            def _find_message(mid: int) -> Optional[ChatMessage]:
                rows = list(
                    session.scalars(
                        select(ChatMessage).where(
                            ChatMessage.chat_id.in_(variants),
                            ChatMessage.message_id == mid,
                        )
                    ).all()
                )
                if not rows:
                    return None
                for row in rows:
                    if row.chat_id == chat_id_v:
                        return row
                return rows[0]

            selected: Dict[int, ChatMessage] = {}
            roles: Dict[int, List[str]] = {}

            def _add(row: Optional[ChatMessage], role: str) -> bool:
                if row is None:
                    return False
                mid = int(row.message_id)
                if mid in selected:
                    if role not in roles.setdefault(mid, []):
                        roles[mid].append(role)
                    return False
                if len(selected) >= max_v:
                    return False
                selected[mid] = row
                roles[mid] = [role]
                return True

            trigger = _find_message(message_id_v)
            missing_parent_ids: List[int] = []
            notes: List[str] = []
            truncated = False
            trigger_missing = trigger is None
            parent_ids: List[int] = []
            related_reply_ids: List[int] = []
            nearby_ids: List[int] = []
            search_terms: List[str] = []

            if trigger is not None:
                _add(trigger, "trigger")
            else:
                notes.append(
                    f"Triggering message {message_id_v} is not present in Persona's "
                    "archive; discussion context may be incomplete."
                )

            # 1) Follow the parent reply chain from the triggering message.
            if trigger is not None and include_chain:
                current = trigger
                seen_chain = {int(trigger.message_id)}
                while current.reply_to_message_id:
                    parent_id = int(current.reply_to_message_id)
                    if parent_id in seen_chain:
                        break
                    parent = _find_message(parent_id)
                    if parent is None:
                        missing_parent_ids.append(parent_id)
                        notes.append(
                            f"Parent message {parent_id} is missing from Persona's "
                            "archive; reply-chain context is incomplete."
                        )
                        break
                    if not _add(parent, "parent"):
                        truncated = True
                        break
                    seen_chain.add(parent_id)
                    parent_ids.append(parent_id)
                    current = parent

                # 2/3/4) Retrieve direct replies to chain messages and nested
                # replies recursively (breadth-first), respecting the budget.
                # A missing parent id is still expanded so archived sibling
                # replies to that same parent can be returned when available.
                frontier: List[int] = sorted(set(selected.keys()) | set(missing_parent_ids))
                expanded: set = set()
                while frontier:
                    to_expand = [mid for mid in frontier if mid not in expanded]
                    if not to_expand:
                        break
                    if len(selected) >= max_v:
                        # Check whether more replies exist so truncated is truthful.
                        exists_more = session.scalar(
                            select(func.count())
                            .select_from(ChatMessage)
                            .where(
                                ChatMessage.chat_id.in_(variants),
                                ChatMessage.reply_to_message_id.in_(to_expand),
                            )
                        )
                        if exists_more:
                            truncated = True
                        break
                    children = list(
                        session.scalars(
                            select(ChatMessage)
                            .where(
                                ChatMessage.chat_id.in_(variants),
                                ChatMessage.reply_to_message_id.in_(to_expand),
                            )
                            .order_by(
                                ChatMessage.timestamp.asc(),
                                ChatMessage.message_id.asc(),
                            )
                            .limit(max_v * 4)
                        ).all()
                    )
                    next_frontier: List[int] = []
                    for child in children:
                        child_id = int(child.message_id)
                        if child_id in selected:
                            continue
                        if len(selected) >= max_v:
                            truncated = True
                            break
                        _add(child, "reply" if child_id != message_id_v else "trigger")
                        if child_id not in related_reply_ids and child_id != message_id_v:
                            related_reply_ids.append(child_id)
                        next_frontier.append(child_id)
                    expanded.update(to_expand)
                    frontier = sorted(set(next_frontier))

            # 5/6) Nearby/recent context when useful and within budget.
            if include_recent and len(selected) < max_v:
                anchor = trigger
                if parent_ids:
                    oldest = min(
                        (selected[mid] for mid in parent_ids if mid in selected),
                        key=lambda r: (r.timestamp or datetime.min, r.message_id),
                    )
                    anchor = oldest
                elif trigger is None:
                    # Without the trigger, fall back to the latest archived rows.
                    recent_rows = list(
                        session.scalars(
                            select(ChatMessage)
                            .where(ChatMessage.chat_id.in_(variants))
                            .order_by(
                                ChatMessage.timestamp.desc(),
                                ChatMessage.message_id.desc(),
                            )
                            .limit(max_v * 2)
                        ).all()
                    )
                    for row in recent_rows:
                        if not _add(row, "recent"):
                            truncated = True
                            break
                    for row in selected.values():
                        if row.message_id != message_id_v and row.message_id not in nearby_ids:
                            nearby_ids.append(int(row.message_id))

                if anchor is not None and trigger is not None:
                    # Derive topic terms from the trigger message itself when it
                    # contains more than the bare trigger word.
                    try:
                        from bot.group_commands.trigger import opinion_search_terms

                        search_terms = opinion_search_terms(trigger.text or "")
                    except Exception:
                        search_terms = []

                    default_lookback = timedelta(hours=24)
                    delta = (
                        timedelta(hours=lookback_v)
                        if lookback_v is not None
                        else default_lookback
                    )
                    window_start = (anchor.timestamp or trigger.timestamp) - delta
                    window_end = trigger.timestamp or anchor.timestamp

                    # If the trigger asks about a topic, prefer archived messages
                    # mentioning those terms inside the lookback window.
                    if search_terms:
                        term_conditions = [
                            ChatMessage.normalized_text.like(f"%{term}%")
                            for term in search_terms[:6]
                        ]
                        if term_conditions:
                            matched = list(
                                session.scalars(
                                    select(ChatMessage)
                                    .where(
                                        ChatMessage.chat_id.in_(variants),
                                        ChatMessage.timestamp >= window_start,
                                        ChatMessage.timestamp <= window_end,
                                        or_(*term_conditions),
                                    )
                                    .order_by(
                                        ChatMessage.timestamp.desc(),
                                        ChatMessage.message_id.desc(),
                                    )
                                    .limit(max_v * 2)
                                ).all()
                            )
                            for row in matched:
                                mid = int(row.message_id)
                                if mid in selected or mid == message_id_v:
                                    continue
                                if len(selected) >= max_v:
                                    truncated = True
                                    break
                                if _add(row, "topic_match"):
                                    nearby_ids.append(mid)

                    # Fill the rest with the nearest archived messages around the
                    # discussion anchor/trigger (not an arbitrary latest-50 dump).
                    if len(selected) < max_v:
                        before_rows = list(
                            session.scalars(
                                select(ChatMessage)
                                .where(
                                    ChatMessage.chat_id.in_(variants),
                                    ChatMessage.timestamp >= window_start,
                                    ChatMessage.timestamp <= window_end,
                                )
                                .order_by(
                                    ChatMessage.timestamp.desc(),
                                    ChatMessage.message_id.desc(),
                                )
                                .limit(max_v * 3)
                            ).all()
                        )
                        for row in before_rows:
                            mid = int(row.message_id)
                            if mid in selected:
                                continue
                            if len(selected) >= max_v:
                                truncated = True
                                break
                            if _add(row, "recent"):
                                nearby_ids.append(mid)

            messages = [
                _message_to_dict(row)
                for row in sorted(
                    selected.values(),
                    key=lambda r: (
                        r.timestamp or datetime.min,
                        r.message_id,
                    ),
                )
            ]
            incomplete = bool(missing_parent_ids or trigger_missing)
            if missing_parent_ids:
                incomplete_reasons = [
                    f"Parent message {mid} is missing from Persona's archive"
                    for mid in missing_parent_ids
                ]
            elif trigger_missing:
                incomplete_reasons = [
                    f"Triggering message {message_id_v} is missing from Persona's archive"
                ]
            else:
                incomplete_reasons = []
            notes.append(
                "Only messages archived locally by Persona are available; Telegram "
                "Bot API cannot fetch arbitrary historical messages."
            )
            return success_result(
                chat_id=chat_id_v,
                message_id=message_id_v,
                trigger_message=_message_to_dict(trigger) if trigger is not None else None,
                messages=messages,
                message_count=len(messages),
                count=len(messages),
                max_messages=max_v,
                truncated=truncated,
                incomplete_context=incomplete,
                context_complete=not incomplete,
                incomplete_reasons=incomplete_reasons,
                missing_message_ids=missing_parent_ids,
                missing_parent_message_ids=missing_parent_ids,
                parent_message_ids=parent_ids,
                related_reply_message_ids=related_reply_ids,
                nearby_message_ids=sorted(set(nearby_ids)),
                context_roles={str(mid): role_list for mid, role_list in roles.items()},
                search_terms=search_terms,
                lookback_hours=lookback_v,
                notes=notes,
            )
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("get_discussion_context failed")
        return error_result("Could not retrieve discussion context")


_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "you", "are", "but", "not",
    "have", "was", "were", "from", "they", "what", "your", "about", "there",
    "این", "آن", "برای", "که", "را", "با", "از", "به", "در", "و", "یا", "هم",
    "یک", "من", "تو", "او", "ما", "شما", "آنها", "است", "بود", "شد", "می",
}


def get_member_context(
    chat_id: Any,
    *,
    user_id: Optional[Any] = None,
    username: Optional[str] = None,
    include_recent_messages: bool = True,
    recent_message_limit: Any = 20,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Return stored profile + recent messages for one member.

    Telegram Bot API does not expose arbitrary members' profile bios; the
    result explicitly marks that field unavailable instead of guessing.
    """
    try:
        chat_id_v = validate_chat_access(chat_id)
        if user_id is None and not username:
            raise ToolError("Provide either 'user_id' or 'username'")
        if user_id is not None:
            if isinstance(user_id, bool):
                raise ToolError("'user_id' must be an integer")
            try:
                user_id_v = int(user_id)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ToolError("'user_id' must be an integer") from exc
        else:
            user_id_v = None
        username_clean = str(username).strip().lstrip("@") if username is not None else None
        if username is not None and not username_clean:
            raise ToolError("'username' must not be empty")
        recent_limit = validate_limit(recent_message_limit, default=20, name="recent_message_limit")

        variants = chat_id_variants(chat_id_v)
        session, owned = _session_scope(db)
        try:
            user: Optional[User] = None
            if user_id_v is not None:
                user = session.get(User, user_id_v)
            if user is None and username_clean:
                user = session.scalar(
                    select(User).where(func.lower(User.username) == username_clean.lower())
                )
            resolved_id = user.id if user is not None else user_id_v
            if resolved_id is None and username_clean:
                # Fall back to sender_id seen in archived messages.
                msg = session.scalar(
                    select(ChatMessage)
                    .where(
                        ChatMessage.chat_id.in_(variants),
                        func.lower(func.coalesce(ChatMessage.sender_username, ""))
                        == username_clean.lower(),
                    )
                    .order_by(ChatMessage.timestamp.desc())
                )
                if msg is not None:
                    resolved_id = msg.sender_id

            sender_conditions = []
            if resolved_id is not None:
                sender_conditions.append(ChatMessage.sender_id == resolved_id)
            if username_clean:
                sender_conditions.append(
                    func.lower(func.coalesce(ChatMessage.sender_username, ""))
                    == username_clean.lower()
                )
            if not sender_conditions and user is not None:
                display = user.display_name
                sender_conditions.append(ChatMessage.sender_display_name == display)

            msg_stmt = select(ChatMessage).where(ChatMessage.chat_id.in_(variants))
            if sender_conditions:
                msg_stmt = msg_stmt.where(or_(*sender_conditions))
            else:
                msg_stmt = msg_stmt.where(ChatMessage.id == -1)  # no known identity

            if user is None and not sender_conditions:
                return error_result(
                    "Member not found in Persona's records",
                    chat_id=chat_id_v,
                    user_id=user_id_v,
                    username=username_clean,
                )

            recent_rows: List[ChatMessage] = []
            if include_recent_messages:
                recent_rows = list(
                    session.scalars(
                        msg_stmt.order_by(
                            ChatMessage.timestamp.desc(), ChatMessage.message_id.desc()
                        ).limit(recent_limit)
                    ).all()
                )
            if user is None:
                # Build public identity from archived sender snapshot.
                sample = session.scalar(
                    msg_stmt.order_by(ChatMessage.timestamp.desc()).limit(1)
                )
                if sample is None:
                    return error_result(
                        "Member not found in Persona's records",
                        chat_id=chat_id_v,
                        user_id=user_id_v,
                        username=username_clean,
                    )
                profile = {
                    "user_id": sample.sender_id,
                    "username": sample.sender_username,
                    "first_name": None,
                    "last_name": None,
                    "display_name": sample.sender_display_name,
                }
                shared = {}
            else:
                profile = {
                    "user_id": user.id,
                    "username": user.username,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "display_name": user.display_name,
                }
                shared = {}
                for field in ("bio", "mbti", "enneagram", "socionics", "avatar"):
                    value = getattr(user, field, None)
                    if value and value not in {"XXXX", "XwX", "XXX"}:
                        shared[field] = value

            total_messages = int(session.scalar(msg_stmt.with_only_columns(func.count(ChatMessage.id))) or 0)
            last_row = session.scalar(
                msg_stmt.order_by(ChatMessage.timestamp.desc()).limit(1)
            )
            type_counts = dict(
                session.execute(
                    select(ChatMessage.message_type, func.count(ChatMessage.id))
                    .where(ChatMessage.id.in_([r.id for r in recent_rows]))
                    .group_by(ChatMessage.message_type)
                ).all()
            ) if recent_rows else {}

            # Topic extraction from recently archived text (clearly inference).
            topic_rows = list(
                session.scalars(
                    msg_stmt.where(ChatMessage.text.is_not(None))
                    .order_by(ChatMessage.timestamp.desc())
                    .limit(200)
                ).all()
            )
            counts: Counter = Counter()
            for row in topic_rows:
                for tok in text_tokens(row.normalized_text or "", limit=50):
                    if len(tok) >= 3 and tok not in _STOPWORDS:
                        counts[tok] += 1
            topics = [
                {"topic": tok, "mentions": n, "source": "inferred_from_messages"}
                for tok, n in counts.most_common(10)
                if n >= 2
            ]

            recent_dicts = [_message_to_dict(r) for r in recent_rows]
            return success_result(
                chat_id=chat_id_v,
                user_id=profile["user_id"],
                username=profile["username"],
                first_name=profile["first_name"],
                last_name=profile["last_name"],
                display_name=profile["display_name"],
                bio=None,
                bio_accessible=False,
                telegram_profile={
                    **profile,
                    "bio": None,
                    "bio_accessible": False,
                    "bio_note": (
                        "Telegram Bot API does not expose arbitrary group members' "
                        "profile bios; no bio was fabricated."
                    ),
                },
                explicitly_shared_profile=shared,
                recent_messages=recent_dicts,
                messages=recent_dicts,
                recent_activity={
                    "archived_message_count": total_messages,
                    "last_message_at": datetime_to_iso(last_row.timestamp) if last_row else None,
                    "recent_message_types": type_counts,
                },
                frequently_discussed_topics=topics,
                notes=[
                    "Profile fields come from Telegram Bot API objects or the member's "
                    "explicitly shared Persona profile.",
                    "Topics are simple token-frequency inferences from archived messages.",
                    "No psychological diagnoses or fabricated biography are generated.",
                ],
            )
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("get_member_context failed")
        return error_result("Could not load member context")
