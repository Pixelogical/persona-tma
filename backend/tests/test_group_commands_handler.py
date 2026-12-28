from __future__ import annotations

import asyncio
from datetime import datetime

from aiogram.enums import ParseMode
from aiogram.types import Chat, Message, User

from config import settings
from bot.group_commands.router import handle_group_command


class _FakeBot:
    def __init__(self):
        self.sent = []
        self.actions = []

    async def __call__(self, method, **kwargs):
        # aiogram 3 emits bound TelegramMethod objects through Bot.__call__.
        self.sent.append(
            {
                "chat_id": getattr(method, "chat_id", None),
                "text": getattr(method, "text", None),
                "kwargs": {
                    "parse_mode": getattr(method, "parse_mode", None),
                    "link_preview_options": getattr(method, "link_preview_options", None),
                    "reply_to_message_id": getattr(method, "reply_to_message_id", None),
                },
            }
        )
        return None

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, action))


def _message(text, bot, *, chat_id=-3784999585, user_id=987654, chat_type="supergroup"):
    return Message(
        message_id=77,
        date=datetime.now(),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, is_bot=False, first_name="Tester"),
        text=text,
    ).as_(bot)


def _configure(monkeypatch):
    monkeypatch.setattr(settings, "group_commands_enabled", True)
    monkeypatch.setattr(settings, "group_commands_chat_ids", "-3784999585")
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "group_commands_user_cooldown_sec", 60)


def test_handler_local_help_replies_in_group_and_skips_cooldown(monkeypatch):
    _configure(monkeypatch)
    bot = _FakeBot()
    first = _message("پرسونا راهنما", bot)
    second = _message("persona help!", bot)

    asyncio.run(handle_group_command(first))
    # Local help must not consume the model-call cooldown.
    asyncio.run(handle_group_command(second))

    assert len(bot.sent) == 2
    assert bot.sent[0]["chat_id"] == -3784999585
    assert "دستورهای گروهی پرسونا" in bot.sent[0]["text"]
    assert "Persona group commands" in bot.sent[1]["text"]
    for sent in bot.sent:
        assert sent["kwargs"]["parse_mode"] == ParseMode.HTML
        assert sent["kwargs"]["link_preview_options"].is_disabled is True


def test_handler_ignores_non_trigger_text(monkeypatch):
    _configure(monkeypatch)
    bot = _FakeBot()
    message = _message("my persona top 5", bot)

    asyncio.run(handle_group_command(message))

    assert bot.sent == []


def test_handler_replies_with_localized_too_long_message(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(settings, "group_commands_max_input_chars", 20)
    bot = _FakeBot()
    message = _message("persona top songs please " + "x" * 30, bot)

    asyncio.run(handle_group_command(message))

    assert len(bot.sent) == 1
    assert "command is too long" in bot.sent[0]["text"]