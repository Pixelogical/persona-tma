"""Persistent reminders and an in-process asyncio delivery scheduler."""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from assistant_tools.common import (
    ToolError,
    datetime_to_iso,
    error_result,
    get_zoneinfo,
    parse_datetime,
    success_result,
    validate_chat_access,
    validate_limit,
)
from config import settings
from database import SessionLocal
from models import Reminder

log = logging.getLogger("persona.assistant.reminders")

_ALLOWED_RECURRENCE = {"once", "none", "daily", "weekly"}
_ALLOWED_STATUS = {"pending", "sending", "delivered", "failed", "cancelled"}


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


def reminder_to_dict(row: Reminder) -> Dict[str, Any]:
    tz_name = row.timezone or getattr(settings, "default_timezone", "Asia/Tehran")
    local_iso = None
    try:
        tz = get_zoneinfo(tz_name)
        local = row.remind_at.replace(tzinfo=timezone.utc).astimezone(tz)
        local_iso = local.isoformat()
    except Exception:
        pass
    return {
        "id": row.id,
        "chat_id": row.chat_id,
        "user_id": row.user_id,
        "message": row.message,
        "remind_at": datetime_to_iso(row.remind_at),
        "remind_at_utc": datetime_to_iso(row.remind_at),
        "remind_at_local": local_iso,
        "timezone": tz_name,
        "recurrence": row.recurrence,
        "status": row.status,
        "created_at": datetime_to_iso(row.created_at),
        "delivered_at": datetime_to_iso(row.delivered_at),
        "cancelled_at": datetime_to_iso(row.cancelled_at),
        "last_delivery_status": row.last_delivery_status,
        "last_error": row.last_error,
        "delivery_attempts": row.delivery_attempts,
    }


def create_reminder(
    chat_id: Any,
    message: Any,
    remind_at: Any,
    *,
    user_id: Optional[Any] = None,
    timezone: Optional[str] = None,
    recurrence: Optional[str] = None,
    created_by_id: Optional[int] = None,
    timezone_name: Optional[str] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Create a persistent one-time (or simple daily/weekly) reminder."""
    try:
        chat_id_v = validate_chat_access(chat_id)
        if not isinstance(message, str) or not message.strip():
            raise ToolError("'message' is required and must be non-empty text")
        text_value = message.strip()
        if len(text_value) > 2000:
            raise ToolError("'message' must be 2000 characters or fewer")
        tz_arg = timezone if timezone is not None else timezone_name
        tz_name = (
            (tz_arg or getattr(settings, "default_timezone", "Asia/Tehran") or "Asia/Tehran").strip()
        )
        get_zoneinfo(tz_name)  # validate
        remind_utc = parse_datetime(remind_at, timezone_name=tz_name, field="remind_at")
        rec = "once" if recurrence is None else str(recurrence).strip().lower()
        if rec not in _ALLOWED_RECURRENCE:
            raise ToolError(
                "Unsupported recurrence; use once, daily or weekly",
                supported_recurrence=["once", "daily", "weekly"],
            )
        if rec == "none":
            rec = "once"
        user_id_v = None
        if user_id is not None:
            if isinstance(user_id, bool):
                raise ToolError("'user_id' must be an integer")
            try:
                user_id_v = int(user_id)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ToolError("'user_id' must be an integer") from exc

        session, owned = _session_scope(db)
        try:
            row = Reminder(
                chat_id=chat_id_v,
                user_id=user_id_v,
                message=text_value,
                remind_at=remind_utc,
                timezone=tz_name,
                recurrence=rec,
                status="pending",
                created_by_id=created_by_id,
            )
            session.add(row)
            session.flush()
            session.commit()
            return success_result(
                reminder=reminder_to_dict(row),
                reminder_id=row.id,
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
        log.exception("create_reminder failed")
        return error_result("Could not create reminder")


def get_reminders(
    *,
    chat_id: Optional[Any] = None,
    user_id: Optional[Any] = None,
    status: Optional[str] = None,
    limit: Any = 50,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    try:
        limit_v = validate_limit(limit, default=50, name="limit")
        session, owned = _session_scope(db)
        try:
            stmt = select(Reminder)
            if chat_id is not None:
                cid = validate_chat_access(chat_id)
                stmt = stmt.where(Reminder.chat_id == cid)
            if user_id is not None:
                if isinstance(user_id, bool):
                    raise ToolError("'user_id' must be an integer")
                try:
                    uid = int(user_id)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ToolError("'user_id' must be an integer") from exc
                stmt = stmt.where(Reminder.user_id == uid)
            if status is not None:
                st = str(status).strip().lower()
                if st not in _ALLOWED_STATUS:
                    raise ToolError(
                        f"Unknown reminder status '{status}'",
                        supported_statuses=sorted(_ALLOWED_STATUS),
                    )
                stmt = stmt.where(Reminder.status == st)
            rows = list(
                session.scalars(
                    stmt.order_by(Reminder.remind_at.asc(), Reminder.id.asc()).limit(limit_v)
                ).all()
            )
            reminders = [reminder_to_dict(r) for r in rows]
            return success_result(
                count=len(rows),
                reminders=reminders,
                results=reminders,
            )
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("get_reminders failed")
        return error_result("Could not load reminders")


def cancel_reminder(
    reminder_id: Any,
    *,
    chat_id: Optional[Any] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    try:
        if isinstance(reminder_id, bool):
            raise ToolError("'reminder_id' must be an integer")
        try:
            rid = int(reminder_id)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'reminder_id' must be an integer") from exc
        cid = validate_chat_access(chat_id) if chat_id is not None else None
        session, owned = _session_scope(db)
        try:
            row = session.get(Reminder, rid)
            if row is None or (cid is not None and row.chat_id != cid):
                return error_result("Reminder not found", reminder_id=rid)
            if row.status == "delivered":
                return error_result("Reminder was already delivered", reminder_id=rid)
            if row.status == "cancelled":
                return success_result(
                    action="unchanged", reminder=reminder_to_dict(row)
                )
            row.status = "cancelled"
            row.cancelled_at = _utcnow()
            row.updated_at = _utcnow()
            session.commit()
            return success_result(action="cancelled", reminder=reminder_to_dict(row))
        except Exception:
            session.rollback()
            raise
        finally:
            if owned:
                session.close()
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("cancel_reminder failed")
        return error_result("Could not cancel reminder")


def _next_recurrence_time(current: datetime, recurrence: str) -> datetime:
    if recurrence == "daily":
        return current + timedelta(days=1)
    if recurrence == "weekly":
        return current + timedelta(weeks=1)
    return current


async def process_due_reminders(
    *,
    now: Optional[datetime] = None,
    bot: Any = None,
    db: Optional[Session] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """Deliver due pending reminders once and record status/errors.

    Rows are atomically moved pending -> sending before delivery, so a second
    scheduler tick cannot send the same reminder again.
    """
    now_utc = _to_utc_naive(now) or _utcnow()
    session, owned = _session_scope(db)
    delivered: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    try:
        due_ids = list(
            session.scalars(
                select(Reminder.id)
                .where(Reminder.status == "pending", Reminder.remind_at <= now_utc)
                .order_by(Reminder.remind_at.asc(), Reminder.id.asc())
                .limit(max(1, min(int(limit), 100)))
            ).all()
        )
        if not due_ids:
            return success_result(delivered=0, failed=0, results=[])

        if bot is None:
            from bot.bot import get_bot

            bot = get_bot()

        for rid in due_ids:
            claim = session.execute(
                update(Reminder)
                .where(Reminder.id == rid, Reminder.status == "pending")
                .values(
                    status="sending",
                    delivery_attempts=Reminder.delivery_attempts + 1,
                    updated_at=_utcnow(),
                )
            )
            session.commit()
            if claim.rowcount != 1:
                continue
            session.expire_all()
            row = session.get(Reminder, rid)
            if row is None:
                continue
            text_value = f"⏰ Reminder: {html.escape(row.message)}"
            try:
                await bot.send_message(chat_id=row.chat_id, text=text_value)
                delivered_at = _utcnow()
                row.delivered_at = delivered_at
                row.last_delivery_status = "delivered"
                row.last_error = None
                if row.recurrence in {"daily", "weekly"}:
                    next_time = _next_recurrence_time(row.remind_at, row.recurrence)
                    # If the scheduler was down for a long time, keep the next
                    # occurrence in the future rather than flooding immediately.
                    while next_time <= now_utc:
                        next_time = _next_recurrence_time(next_time, row.recurrence)
                    row.remind_at = next_time
                    row.status = "pending"
                else:
                    row.status = "delivered"
                row.updated_at = delivered_at
                session.commit()
                delivered.append(reminder_to_dict(row))
            except Exception as exc:
                row.status = "failed"
                row.last_delivery_status = "failed"
                row.last_error = str(exc)[:2000]
                row.updated_at = _utcnow()
                session.commit()
                failed.append(reminder_to_dict(row))
        return success_result(
            delivered=len(delivered),
            failed=len(failed),
            results=delivered + failed,
        )
    except Exception:
        session.rollback()
        log.exception("process_due_reminders failed")
        return error_result("Could not process reminders")
    finally:
        if owned:
            session.close()


async def run_reminder_scheduler() -> None:
    """Background loop started with the FastAPI lifespan."""
    interval = max(1.0, float(getattr(settings, "reminder_poll_interval_sec", 5.0) or 5.0))
    while True:
        try:
            await process_due_reminders()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            log.exception("reminder scheduler tick failed")
        await asyncio.sleep(interval)
