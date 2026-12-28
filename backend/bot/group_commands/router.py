"""Aiogram router for read-only bilingual group commands."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Dict, Optional, Tuple

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import BaseFilter
from aiogram.types import LinkPreviewOptions, Message

from config import settings
from database import SessionLocal
from schemas import SongOut
from bot.group_commands import render
from bot.group_commands.interpreter import InterpreterError, interpret_command
from bot.group_commands.queries import find_replied_song_view
from bot.group_commands.service import execute_intent
from bot.group_commands.trigger import (
    is_allowed_command_chat,
    parse_chat_id_allowlist,
    parse_trigger,
)
from bot.group_commands.trigger import Trigger

log = logging.getLogger("persona.group_commands")

router = Router(name="group_commands")

_semaphore: Optional[asyncio.Semaphore] = None
_last_activity: Dict[Tuple[int, int], float] = {}


def readiness_issue() -> Optional[str]:
    """Why group commands are unavailable, or None when fully configured."""
    if not settings.group_commands_enabled:
        return "GROUP_COMMANDS_ENABLED is false"
    if not parse_chat_id_allowlist(settings.group_commands_chat_ids):
        return "GROUP_COMMANDS_CHAT_IDS is empty"
    if not settings.group_commands_llm_api_key.strip():
        return "GROUP_COMMANDS_LLM_API_KEY is empty"
    if not settings.group_commands_llm_base_url.strip():
        return "GROUP_COMMANDS_LLM_BASE_URL is empty"
    if not settings.group_commands_llm_model.strip():
        return "GROUP_COMMANDS_LLM_MODEL is empty"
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


class GroupCommandFilter(BaseFilter):
    """Match only real command messages in the allowlisted group(s).

    Everything else must NOT match, so non-triggered group text falls through
    to the existing legacy handlers untouched.
    """

    async def __call__(self, message: Message) -> bool:
        if not _feature_ready():
            return False
        if message.chat.type not in {"group", "supergroup"}:
            return False
        if not message.text:
            return False
        if message.from_user is None or message.from_user.is_bot:
            return False
        if not is_allowed_command_chat(message.chat.id):
            return False
        return parse_trigger(message.text) is not None


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(
            max(1, int(settings.group_commands_max_concurrent or 1))
        )
    return _semaphore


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


def _replied_song(message: Message) -> Optional[SongOut]:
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

    db = SessionLocal()
    try:
        return find_replied_song_view(
            db,
            message.chat.id,
            file_unique_id=unique_id,
            message_id=target.message_id,
        )
    finally:
        db.close()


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
    F.chat.type.in_({"group", "supergroup"}),
    F.text,
    GroupCommandFilter(),
)
async def handle_group_command(message: Message) -> None:
    sender = message.from_user
    text = message.text or ""
    trigger: Optional[Trigger] = parse_trigger(text)
    if (
        sender is None
        or sender.is_bot
        or trigger is None
        or not _feature_ready()
        or not is_allowed_command_chat(message.chat.id)
    ):
        return

    lang = trigger.reply_language
    max_chars = max(20, int(settings.group_commands_max_input_chars or 500))
    if len(text) > max_chars:
        await _send_reply(message, render.render_too_long(lang, max_chars))
        return

    # Bare trigger / "help" / "راهنما" never calls the model and does not
    # consume the model-call cooldown.
    if trigger.is_local_help:
        await _send_reply(message, render.render_help(lang))
        return

    if _cooldown_remaining(message.chat.id, sender.id) > 0:
        log.debug(
            "group command ignored during cooldown (chat=%s user=%s)",
            message.chat.id,
            sender.id,
        )
        return

    target = message.reply_to_message
    has_reply_target = target is not None
    reply_song: Optional[SongOut] = None
    if target is not None:
        try:
            reply_song = _replied_song(message)
        except Exception:
            log.exception("could not resolve replied song for group command")
            reply_song = None

    await _send_typing(message)

    try:
        async with _get_semaphore():
            intent = await interpret_command(
                trigger.remainder,
                has_replied_song=reply_song is not None,
            )
    except InterpreterError as exc:
        log.warning(
            "group command interpretation failed in chat %s (msg %s): %s",
            message.chat.id,
            message.message_id,
            type(exc).__name__,
        )
        await _send_reply(message, render.render_error(lang))
        return
    except Exception:
        log.exception(
            "unexpected group command interpreter failure in chat %s (msg %s)",
            message.chat.id,
            message.message_id,
        )
        await _send_reply(message, render.render_error(lang))
        return

    db = SessionLocal()
    try:
        reply_text = execute_intent(
            db,
            intent,
            lang,
            reply_song=reply_song,
            has_reply_target=has_reply_target,
            requester_id=sender.id,
        )
    except Exception:
        log.exception(
            "group command execution failed (intent=%s, chat=%s, msg=%s)",
            intent.intent,
            message.chat.id,
            message.message_id,
        )
        reply_text = render.render_error(lang)
    finally:
        db.close()

    log.info(
        "group command handled: intent=%s confidence=%.2f chat=%s user=%s msg=%s",
        intent.intent,
        intent.confidence,
        message.chat.id,
        sender.id,
        message.message_id,
    )
    await _send_reply(message, reply_text)