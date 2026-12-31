"""Aiogram router for the general read-only database assistant trigger."""
from __future__ import annotations

import asyncio
import html
import logging
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import BaseFilter
from aiogram.types import LinkPreviewOptions, Message, Update

from config import settings
from database_tools import filter_database
from bot.group_commands import render
from bot.group_commands.interpreter import InterpreterError, run_command
from bot.group_commands.opinion import generate_contextual_opinion
from bot.group_commands.topic_intent import TopicIntent, detect_topic_intent
from bot.group_commands.trigger import (
    detects_persian,
    is_allowed_command_chat,
    parse_chat_id_allowlist,
    parse_trigger,
)
from bot.group_commands.trigger import Trigger

log = logging.getLogger("persona.group_commands")

router = Router(name="group_commands")

_semaphore: Optional[asyncio.Semaphore] = None
_last_activity: Dict[Tuple[int, int], float] = {}
# Deduplicates repeated processing of the same Telegram update/message.
# Bounded in-memory LRU with TTL; no second update consumer is involved.
_handled_events: "OrderedDict[str, float]" = OrderedDict()
_DEDUP_TTL_SEC = 3600.0
_DEDUP_MAX_ENTRIES = 4096


def _llm_readiness_issue() -> Optional[str]:
    if not settings.group_commands_enabled:
        return "GROUP_COMMANDS_ENABLED is false"
    if not settings.group_commands_llm_api_key.strip():
        return "GROUP_COMMANDS_LLM_API_KEY is empty"
    if not settings.group_commands_llm_base_url.strip():
        return "GROUP_COMMANDS_LLM_BASE_URL is empty"
    if not settings.group_commands_llm_model.strip():
        return "GROUP_COMMANDS_LLM_MODEL is empty"
    return None


def readiness_issue() -> Optional[str]:
    """Why group commands are unavailable, or None when fully configured."""
    llm_issue = _llm_readiness_issue()
    if llm_issue:
        return llm_issue
    if not parse_chat_id_allowlist(settings.group_commands_chat_ids):
        return "GROUP_COMMANDS_CHAT_IDS is empty"
    return None


def log_startup_status() -> None:
    if not settings.group_commands_enabled:
        log.info("Group commands are disabled")
        return
    issue = readiness_issue()
    if issue:
        log.warning("Group commands are enabled but inactive: %s", issue)
        return
    ids = sorted(parse_chat_id_allowlist(settings.group_commands_chat_ids))
    log.info(
        "Group commands enabled for chat ids %s (model=%s, read-only)",
        ids,
        settings.group_commands_llm_model,
    )


def _feature_ready() -> bool:
    return readiness_issue() is None


def _llm_ready() -> bool:
    return _llm_readiness_issue() is None


def _message_is_allowed(message: Message, trigger: Optional[Trigger]) -> bool:
    if trigger is None or not _llm_ready():
        return False
    chat_type = message.chat.type
    if chat_type in {"group", "supergroup"}:
        return is_allowed_command_chat(message.chat.id)
    if chat_type == "private":
        # Direct messages only support the explicit opinion invocation; the
        # group allowlist does not apply to private chats with the bot.
        return trigger.is_opinion
    return False


class GroupCommandFilter(BaseFilter):
    """Match only real command messages in the allowlisted group(s).

    Everything else must NOT match, so non-triggered group text falls through
    to the existing legacy handlers untouched.
    """

    async def __call__(self, message: Message) -> bool:
        if not _llm_ready():
            return False
        if message.chat.type not in {"group", "supergroup", "private"}:
            return False
        if not message.text:
            return False
        if message.from_user is None or message.from_user.is_bot:
            return False
        trigger = parse_trigger(message.text)
        if trigger is not None:
            return _message_is_allowed(message, trigger)
        # Standalone explicit topic requests (e.g. "یه موضوع جدید بده") are
        # accepted only in allowlisted groups and only when the deterministic
        # parser recognizes a clear request frame.
        if (
            message.chat.type in {"group", "supergroup"}
            and _llm_ready()
            and is_allowed_command_chat(message.chat.id)
            and detect_topic_intent(message.text) is not None
        ):
            return True
        return False


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(
            max(1, int(settings.group_commands_max_concurrent or 1))
        )
    return _semaphore


def _claim_event_key(
    message: Message,
    *,
    event_update: Optional[Update] = None,
    update: Optional[Update] = None,
) -> bool:
    """Claim one Telegram event for handling; False if already processed."""
    upd = event_update or update
    update_id = getattr(upd, "update_id", None) if upd is not None else None
    if update_id is not None:
        key = f"update:{update_id}"
    else:
        text = message.text or ""
        key = f"msg:{message.chat.id}:{message.message_id}:{hash(text)}"
    now = time.monotonic()
    previous = _handled_events.get(key)
    if previous is not None and now - previous < _DEDUP_TTL_SEC:
        return False
    _handled_events[key] = now
    _handled_events.move_to_end(key)
    while len(_handled_events) > _DEDUP_MAX_ENTRIES:
        _handled_events.popitem(last=False)
    return True


def _cooldown_remaining(chat_id: int, user_id: int) -> float:
    """Per-user cooldown inside each chat. 0 means the command may proceed."""
    cooldown = float(settings.group_commands_user_cooldown_sec or 0)
    if cooldown <= 0:
        return 0.0
    now = time.monotonic()
    key = (chat_id, user_id)
    previous = _last_activity.get(key)
    if previous is not None and now - previous < cooldown:
        return cooldown - (now - previous)
    _last_activity[key] = now
    if len(_last_activity) > 2048:
        cutoff = now - cooldown
        stale = [k for k, ts in _last_activity.items() if ts < cutoff]
        for stale_key in stale:
            _last_activity.pop(stale_key, None)
    return 0.0


def _replied_song(message: Message) -> Optional[Dict[str, Any]]:
    """Resolve a replied-to Telegram audio into a compact song context dict."""
    target = message.reply_to_message
    if target is None:
        return None

    unique_id: Optional[str] = None
    if target.audio is not None:
        unique_id = target.audio.file_unique_id
    elif target.document is not None:
        doc = target.document
        mime = (doc.mime_type or "").lower()
        if mime in {"audio/mpeg", "audio/mp3"} or (doc.file_name or "").lower().endswith(
            ".mp3"
        ):
            unique_id = doc.file_unique_id

    try:
        if unique_id:
            result = filter_database(
                table="songs",
                filters=[{"field": "file_unique_id", "op": "=", "value": unique_id}],
                fields=[
                    "id",
                    "title",
                    "artist",
                    "duration",
                    "sender_id",
                    "created_at",
                    "tags",
                    "listeners",
                ],
                sort_by="id",
                sort_order="desc",
                limit=1,
            )
            if result.get("success") and result.get("results"):
                return result["results"][0]

        from models import chat_id_variants

        result = filter_database(
            table="songs",
            filters=[
                {"field": "message_id", "op": "=", "value": target.message_id},
                {
                    "field": "chat_id",
                    "op": "in",
                    "value": chat_id_variants(message.chat.id),
                },
            ],
            fields=[
                "id",
                "title",
                "artist",
                "duration",
                "sender_id",
                "created_at",
                "tags",
                "listeners",
            ],
            sort_by="id",
            sort_order="desc",
            limit=1,
        )
        if result.get("success") and result.get("results"):
            return result["results"][0]
    except Exception:
        log.exception("could not resolve replied song for group command")
    return None


async def _send_reply(message: Message, text: str) -> None:
    if not text:
        return
    try:
        await message.reply(
            text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except TelegramAPIError as exc:
        log.warning(
            "group command reply failed in chat %s (msg %s): %s",
            message.chat.id,
            message.message_id,
            exc,
        )


async def _send_typing(message: Message) -> None:
    try:  # current bot is bound by the dispatcher; typing is only cosmetic
        bot = message.bot
        if bot is not None:
            await bot.send_chat_action(chat_id=message.chat.id, action="typing")
    except Exception:
        pass


@router.message(
    F.chat.type.in_({"group", "supergroup", "private"}),
    F.text,
    GroupCommandFilter(),
)
async def handle_group_command(
    message: Message,
    event_update: Optional[Update] = None,
    update: Optional[Update] = None,
) -> None:
    sender = message.from_user
    text = message.text or ""
    trigger: Optional[Trigger] = parse_trigger(text)
    topic_intent: Optional[TopicIntent] = None
    if trigger is not None:
        if sender is None or sender.is_bot or not _message_is_allowed(message, trigger):
            return
        topic_intent = detect_topic_intent(trigger.remainder)
    else:
        if (
            sender is None
            or sender.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or not _llm_ready()
            or not is_allowed_command_chat(message.chat.id)
        ):
            return
        topic_intent = detect_topic_intent(text)
        if topic_intent is None:
            return

    if not _claim_event_key(message, event_update=event_update, update=update):
        log.debug(
            "duplicate trigger ignored (chat=%s msg=%s)",
            message.chat.id,
            message.message_id,
        )
        return

    lang = trigger.reply_language if trigger is not None else (
        "fa" if detects_persian(text) else "en"
    )
    max_chars = max(20, int(settings.group_commands_max_input_chars or 2048))
    if len(text) > max_chars:
        await _send_reply(message, render.render_too_long(lang, max_chars))
        return

    # Bare trigger / "help" / "راهنما" never calls the model and does not
    # consume the model-call cooldown.
    if trigger is not None and trigger.is_local_help:
        await _send_reply(message, render.render_help(lang))
        return

    if _cooldown_remaining(message.chat.id, sender.id) > 0:
        log.debug(
            "group command ignored during cooldown (chat=%s user=%s)",
            message.chat.id,
            sender.id,
        )
        return

    if topic_intent is not None:
        await _send_typing(message)
        try:
            from bot.topic_scheduler import request_topic_on_demand

            async with _get_semaphore():
                result = await request_topic_on_demand(
                    topic_intent,
                    chat_id=message.chat.id,
                    requested_by_user_id=sender.id,
                    bot=message.bot,
                )
        except Exception:
            log.exception(
                "unexpected topic generation failure in chat %s (msg %s)",
                message.chat.id,
                message.message_id,
            )
            await _send_reply(message, render.render_topic_generation_error(lang))
            return
        if not result.get("success") or not result.get("published"):
            log.warning(
                "topic request failed in chat %s (msg %s): %s",
                message.chat.id,
                message.message_id,
                str(result.get("error") or "not published")[:300],
            )
            await _send_reply(message, render.render_topic_generation_error(lang))
            return
        topic = result.get("topic") or {}
        log.info(
            "topic request handled: chat=%s user=%s msg=%s topic_id=%s status=%s",
            message.chat.id,
            sender.id,
            message.message_id,
            topic.get("id"),
            topic.get("status"),
        )
        return

    if trigger is not None and trigger.is_opinion:
        await _send_typing(message)
        try:
            # Ensure the triggering message itself is present in the local
            # archive even when this handler is invoked outside the polling
            # middleware (archive writes are idempotent).
            try:
                from assistant_tools.history import archive_aiogram_message

                archive_aiogram_message(message)
            except Exception:
                log.debug("could not archive triggering opinion message", exc_info=True)
            async with _get_semaphore():
                answer = await generate_contextual_opinion(
                    text,
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    language_hint=lang,
                )
        except InterpreterError as exc:
            log.warning(
                "contextual opinion failed in chat %s (msg %s): %s: %s",
                message.chat.id,
                message.message_id,
                type(exc).__name__,
                str(exc)[:300],
            )
            await _send_reply(message, render.render_error(lang))
            return
        except Exception:
            log.exception(
                "unexpected contextual opinion failure in chat %s (msg %s)",
                message.chat.id,
                message.message_id,
            )
            await _send_reply(message, render.render_error(lang))
            return
        log.info(
            "contextual opinion answered: chat=%s user=%s msg=%s",
            message.chat.id,
            sender.id,
            message.message_id,
        )
        await _send_reply(message, html.escape(answer))
        return

    target = message.reply_to_message
    has_reply_target = target is not None
    reply_song: Optional[Dict[str, Any]] = None
    if target is not None:
        reply_song = _replied_song(message)

    await _send_typing(message)

    try:
        async with _get_semaphore():
            answer = await run_command(
                trigger.remainder,
                reply_song=reply_song,
                has_reply_target=has_reply_target,
                context={
                    "chat_id": message.chat.id,
                    "message_id": message.message_id,
                    "user_id": sender.id,
                    "username": sender.username,
                    "display_name": getattr(sender, "full_name", None)
                    or sender.first_name,
                    "reply_to_message_id": (
                        target.message_id if target is not None else None
                    ),
                },
            )
    except InterpreterError as exc:
        log.warning(
            "group command LLM/tool execution failed in chat %s (msg %s): %s: %s",
            message.chat.id,
            message.message_id,
            type(exc).__name__,
            str(exc)[:300],
        )
        await _send_reply(message, render.render_error(lang))
        return
    except Exception:
        log.exception(
            "unexpected group command failure in chat %s (msg %s)",
            message.chat.id,
            message.message_id,
        )
        await _send_reply(message, render.render_error(lang))
        return

    log.info(
        "group command handled: chat=%s user=%s msg=%s",
        message.chat.id,
        sender.id,
        message.message_id,
    )
    # Model output is untrusted; render only safe Markdown links/bold to HTML.
    await _send_reply(message, render.render_markdown(answer))
