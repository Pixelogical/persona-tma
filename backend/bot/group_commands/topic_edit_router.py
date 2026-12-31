"""Aiogram router for in-place editing of bot-published topics."""
from __future__ import annotations

import html
import logging
from typing import Optional

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import BaseFilter
from aiogram.types import LinkPreviewOptions, Message, ReactionTypeEmoji, Update

from assistant_tools.topics import get_topic_by_message
from bot.group_commands import render
from bot.group_commands.router import (
    _claim_event_key,
    _cooldown_remaining,
    _get_semaphore,
    _send_typing,
    readiness_issue,
)
from bot.group_commands.topic_edit_intent import detect_topic_edit_intent
from bot.group_commands.trigger import is_allowed_command_chat
from bot.topic_editor import edit_topic, user_can_edit_topic
from config import settings

log = logging.getLogger("persona.topic_edit")

router = Router(name="topic_edit")


def _feature_ready() -> bool:
    return bool(getattr(settings, "topic_editing_enabled", True)) and readiness_issue() is None


def _target_topic(message: Message):
    target = message.reply_to_message
    if target is None:
        return None
    try:
        return get_topic_by_message(message.chat.id, target.message_id)
    except Exception:
        log.exception("could not resolve replied topic for edit")
        return None


class TopicEditFilter(BaseFilter):
    """Only explicit edit instructions replying to a tracked topic message."""

    async def __call__(self, message: Message) -> bool:
        if not _feature_ready():
            return False
        if message.chat.type not in {"group", "supergroup"}:
            return False
        if not message.text or message.from_user is None or message.from_user.is_bot:
            return False
        if not is_allowed_command_chat(message.chat.id):
            return False
        if message.reply_to_message is None:
            return False
        if detect_topic_edit_intent(message.text) is None:
            return False
        return _target_topic(message) is not None


async def _react_thanks(message: Message) -> None:
    # React to the member's edit-order reply (not the bot's edited topic) so
    # Telegram notifies that member that the edit succeeded.
    try:
        await message.react([ReactionTypeEmoji(emoji="👍")])
    except Exception as exc:
        log.info(
            "topic edit reaction failed in chat %s (msg %s): %s",
            message.chat.id,
            message.message_id,
            exc,
        )


async def _reply(message: Message, text: str) -> None:
    if not text:
        return
    try:
        await message.reply(
            text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception as exc:
        log.warning(
            "topic edit reply failed in chat %s (msg %s): %s",
            message.chat.id,
            message.message_id,
            exc,
        )


@router.message(
    F.chat.type.in_({"group", "supergroup"}),
    F.text,
    TopicEditFilter(),
)
async def handle_topic_edit(
    message: Message,
    event_update: Optional[Update] = None,
    update: Optional[Update] = None,
) -> None:
    sender = message.from_user
    if sender is None or sender.is_bot:
        return
    intent = detect_topic_edit_intent(message.text)
    topic = _target_topic(message)
    if intent is None or topic is None:
        return
    if not _claim_event_key(message, event_update=event_update, update=update):
        return

    lang = intent.language
    max_chars = max(20, int(settings.group_commands_max_input_chars or 2048))
    if len(intent.instruction) > max_chars:
        await _reply(message, render.render_too_long(lang, max_chars))
        return

    try:
        allowed = await user_can_edit_topic(
            topic,
            user_id=sender.id,
            chat_id=message.chat.id,
            bot=message.bot,
        )
    except Exception:
        log.exception("topic edit permission check failed")
        allowed = False
    if not allowed:
        await _reply(message, render.render_topic_edit_denied(lang))
        return

    if _cooldown_remaining(message.chat.id, sender.id) > 0:
        log.debug(
            "topic edit ignored during cooldown (chat=%s user=%s)",
            message.chat.id,
            sender.id,
        )
        return

    await _send_typing(message)
    try:
        async with _get_semaphore():
            result = await edit_topic(
                topic_id=int(topic["id"]),
                instruction=intent.instruction,
                language=lang,
                editor_user_id=sender.id,
                editor_username=sender.username,
                bot=message.bot,
            )
    except Exception:
        log.exception(
            "unexpected topic edit failure in chat %s (msg %s)",
            message.chat.id,
            message.message_id,
        )
        await _reply(message, render.render_topic_edit_error(lang))
        return

    status = result.get("status")
    log.info(
        "topic edit handled: chat=%s user=%s msg=%s topic=%s status=%s",
        message.chat.id,
        sender.id,
        message.message_id,
        topic.get("id"),
        status,
    )
    if status == "applied":
        await _react_thanks(message)
    elif status == "clarify":
        await _reply(message, html.escape(str(result.get("clarification") or "")))
    elif status == "changed":
        await _reply(message, render.render_topic_edit_changed(lang))
    elif status == "not_editable":
        await _reply(message, render.render_topic_edit_error(lang))
    else:
        await _reply(message, render.render_topic_edit_error(lang))


__all__ = ["router", "handle_topic_edit"]
