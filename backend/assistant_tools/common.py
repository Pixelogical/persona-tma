"""Shared validation, timezone and access helpers for assistant tools."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any, Optional, Set
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import settings
from models import chat_id_variants


class ToolError(ValueError):
    """Validation/authorization error returned as structured JSON."""

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra


def error_result(message: str, **extra: Any) -> dict:
    out: dict = {"success": False, "error": message}
    out.update(extra)
    return out


def success_result(**payload: Any) -> dict:
    out: dict = {"success": True}
    out.update(payload)
    return out


def _parse_allowlist(raw: str) -> Set[int]:
    ids: Set[int] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            continue
    return ids


def validate_chat_access(chat_id: Any) -> int:
    """Validate an integer chat id and enforce optional chat allowlist."""
    if isinstance(chat_id, bool):
        raise ToolError("'chat_id' must be an integer")
    try:
        value = int(chat_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ToolError("'chat_id' must be an integer") from exc
    allowed = _parse_allowlist(getattr(settings, "assistant_allowed_chat_ids", ""))
    if allowed:
        allowed_expanded: Set[int] = set()
        for cid in allowed:
            allowed_expanded.update(chat_id_variants(cid))
        if value not in allowed_expanded:
            raise ToolError(
                "This chat is not authorized for assistant tools",
                authorized_chats=sorted(allowed),
            )
    return value


def validate_message_id(message_id: Any, name: str = "message_id") -> int:
    if isinstance(message_id, bool):
        raise ToolError(f"'{name}' must be a positive integer")
    try:
        value = int(message_id)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ToolError(f"'{name}' must be a positive integer") from exc
    if value <= 0:
        raise ToolError(f"'{name}' must be a positive integer")
    return value


def validate_limit(value: Any, *, default: int = 20, name: str = "limit") -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ToolError(f"'{name}' must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ToolError(f"'{name}' must be an integer") from exc
    if parsed < 1:
        raise ToolError(f"'{name}' must be at least 1")
    return min(parsed, 100)


def validate_offset(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ToolError("'offset' must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ToolError("'offset' must be an integer") from exc
    if parsed < 0:
        raise ToolError("'offset' must be 0 or greater")
    return parsed


def get_zoneinfo(name: Optional[str]) -> ZoneInfo:
    tz_name = (name or getattr(settings, "default_timezone", "Asia/Tehran") or "Asia/Tehran").strip()
    if not tz_name:
        tz_name = "Asia/Tehran"
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ToolError(f"Unknown timezone '{tz_name}'") from exc


def parse_datetime(
    value: Any,
    *,
    timezone_name: Optional[str] = None,
    field: str = "datetime",
    end_of_day: bool = False,
) -> datetime:
    """Parse ISO-8601 or date input and return naive UTC.

    A naive value uses the explicit timezone or the group's configured
    default timezone; UTC is never silently assumed.
    """
    if value is None:
        raise ToolError(f"'{field}' is required")
    tz = get_zoneinfo(timezone_name)
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.max if end_of_day else time.min)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ToolError(f"'{field}' is required")
        # Accept trailing Z and date-only values.
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                d = date.fromisoformat(text)
                dt = datetime.combine(d, time.max if end_of_day else time.min)
            else:
                if text.endswith(("Z", "z")):
                    text = text[:-1] + "+00:00"
                dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ToolError(
                f"'{field}' must be a valid ISO-8601 date/time: {value!r}"
            ) from exc
    else:
        raise ToolError(f"'{field}' must be an ISO-8601 string or timestamp")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def datetime_to_iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() + "Z"
