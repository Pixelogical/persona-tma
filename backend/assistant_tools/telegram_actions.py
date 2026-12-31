"""Telegram Bot API actions implemented through the existing aiogram bot."""
from __future__ import annotations

import logging
from typing import Any, Optional

from assistant_tools.common import (
    ToolError,
    error_result,
    success_result,
    validate_chat_access,
    validate_message_id,
)
from assistant_tools.history import record_pinned_message

log = logging.getLogger("persona.assistant.telegram")


async def pin_group_message(
    chat_id: Any,
    message_id: Any,
    *,
    bot: Any = None,
    db: Any = None,
) -> Dict[str, Any]:
    """Pin a message with the official Bot API pinChatMessage endpoint.

    Always sends disable_notification=true and verifies the bot is an
    administrator (with pin permission when the member object exposes it).
    """
    try:
        chat_id_v = validate_chat_access(chat_id)
        message_id_v = validate_message_id(message_id)
        if bot is None:
            from bot.bot import get_bot

            bot = get_bot()

        bot_id = getattr(bot, "id", None)
        if bot_id is None:
            try:
                me = await bot.get_me()
                bot_id = getattr(me, "id", None)
            except Exception:
                bot_id = None
        if bot_id is None:
            return error_result("Could not determine the bot's Telegram user id")

        try:
            member = await bot.get_chat_member(chat_id_v, bot_id)
        except Exception as exc:
            return error_result(
                f"Could not verify bot administrator permissions: {exc}",
                chat_id=chat_id_v,
                message_id=message_id_v,
            )

        raw_status = getattr(member, "status", "") or ""
        raw_status = getattr(raw_status, "value", raw_status)
        status = str(raw_status).lower()
        if status.endswith(".administrator"):
            status = "administrator"
        elif status.endswith(".creator"):
            status = "creator"
        elif status.endswith(".member"):
            status = "member"
        if status not in {"administrator", "creator"}:
            return error_result(
                "Bot must be a group administrator to pin messages",
                chat_id=chat_id_v,
                message_id=message_id_v,
                bot_status=status or "unknown",
            )
        if status == "administrator":
            can_pin = getattr(member, "can_pin_messages", None)
            if can_pin is False:
                return error_result(
                    "Bot administator lacks permission to pin messages",
                    chat_id=chat_id_v,
                    message_id=message_id_v,
                )

        try:
            await bot.pin_chat_message(
                chat_id=chat_id_v,
                message_id=message_id_v,
                disable_notification=True,
            )
        except Exception as exc:
            log.warning(
                "pin_chat_message failed chat=%s message=%s: %s",
                chat_id_v,
                message_id_v,
                exc,
            )
            return error_result(
                f"Telegram rejected pin_chat_message: {exc}",
                chat_id=chat_id_v,
                message_id=message_id_v,
                disable_notification=True,
            )

        record = record_pinned_message(
            chat_id_v, message_id_v, db=db
        )
        return success_result(
            chat_id=chat_id_v,
            message_id=message_id_v,
            disable_notification=True,
            pinned=True,
            recorded=bool(record.get("success")),
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        log.exception("pin_group_message failed")
        return error_result("Could not pin message")
