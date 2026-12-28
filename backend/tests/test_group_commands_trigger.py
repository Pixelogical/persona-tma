from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from config import settings
from bot.group_commands.router import GroupCommandFilter
from bot.group_commands.trigger import (
    expand_chat_ids,
    is_allowed_command_chat,
    parse_chat_id_allowlist,
    parse_trigger,
)


@pytest.mark.parametrize(
    "text, verb, remainder, lang",
    [
        ("persona top 5 songs", "persona", "top 5 songs", "en"),
        ("  PeRsOnA, help me", "PeRsOnA", "help me", "en"),
        ("\u200fpersona\ninfo", "persona", "info", "en"),
        ("persona", "persona", "", "en"),
        ("\u202bپرسونا ۵ آهنگ برتر", "پرسونا", "۵ آهنگ برتر", "fa"),
        ("پرسونا، لیست‌پلی سفر", "پرسونا", "لیست‌پلی سفر", "fa"),
        ("پرسونا help", "پرسونا", "help", "en"),
        ("persona 5", "persona", "5", "en"),
        ("پرسونا 5", "پرسونا", "5", "fa"),
    ],
)
def test_trigger_accepts_first_word_only(text, verb, remainder, lang):
    trigger = parse_trigger(text)
    assert trigger is not None
    assert trigger.word == verb
    assert trigger.remainder == remainder
    assert trigger.reply_language == lang


@pytest.mark.parametrize(
    "text",
    [
        "",
        "personality test",
        "personal top 5",
        "my persona top 5",
        "hello persona",
        "@persona top 5",
        "persona-top",
        "persona_top",
        "پرسونای من",
        "پرسونا2",
        "سلام پرسونا",
    ],
)
def test_non_triggers_are_ignored(text):
    assert parse_trigger(text) is None


def test_bare_trigger_and_local_help():
    assert parse_trigger("persona").is_local_help
    assert parse_trigger("پرسونا").is_local_help
    assert parse_trigger("persona help").is_local_help
    assert parse_trigger("Persona HELP!").is_local_help
    assert parse_trigger("پرسونا راهنما").is_local_help
    assert parse_trigger("پرسونا کمک").is_local_help
    assert not parse_trigger("persona help me find songs").is_local_help
    assert not parse_trigger("پرسونا راهنمای لیست‌پلی").is_local_help


def test_allowlist_is_fail_closed_and_tolerates_id_forms():
    raw = "-3784999585, -1009999999999"
    assert parse_chat_id_allowlist(raw) == {-3784999585, -1009999999999}
    assert parse_chat_id_allowlist("") == set()
    assert parse_chat_id_allowlist("not-an-id") == set()

    assert is_allowed_command_chat(-3784999585, raw)
    assert is_allowed_command_chat(-1003784999585, raw)
    assert is_allowed_command_chat(-1009999999999, raw)
    assert is_allowed_command_chat(-9999999999, raw)
    assert not is_allowed_command_chat(-1003784999586, raw)
    assert not is_allowed_command_chat(-3784999585, "")
    assert not is_allowed_command_chat(-3784999585, "bad")
    assert expand_chat_ids([-3784999585]) == {-3784999585, -1003784999585}


class _FakeFilterMessage:
    def __init__(self, text, *, chat_id=-3784999585, chat_type="supergroup", is_bot=False):
        self.text = text
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
        self.from_user = SimpleNamespace(id=55, is_bot=is_bot)


def _set_command_settings(monkeypatch, *, enabled=True, chat_ids="-3784999585"):
    monkeypatch.setattr(settings, "group_commands_enabled", enabled)
    monkeypatch.setattr(settings, "group_commands_chat_ids", chat_ids)
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")


def _filter(message):
    return asyncio.run(GroupCommandFilter()(message))


def test_filter_matches_only_triggered_allowlisted_group_text(monkeypatch):
    _set_command_settings(monkeypatch)
    assert _filter(_FakeFilterMessage("persona top 5")) is True
    assert _filter(_FakeFilterMessage("پرسونا راهنما")) is True
    assert _filter(_FakeFilterMessage("persona", chat_id=-1003784999585)) is True

    # Non-triggers must not match, so they fall through to legacy handlers.
    assert _filter(_FakeFilterMessage("just chatting")) is False
    assert _filter(_FakeFilterMessage("my persona top 5")) is False
    assert _filter(_FakeFilterMessage("persona top 5", chat_id=-123)) is False
    assert _filter(_FakeFilterMessage("persona top 5", chat_type="private")) is False
    assert _filter(_FakeFilterMessage("persona top 5", is_bot=True)) is False
    assert _filter(_FakeFilterMessage("persona top 5", chat_type="channel")) is False


def test_filter_fails_closed_when_disabled_or_unconfigured(monkeypatch):
    _set_command_settings(monkeypatch, enabled=False)
    assert _filter(_FakeFilterMessage("persona top 5")) is False
    _set_command_settings(monkeypatch, chat_ids="")
    assert _filter(_FakeFilterMessage("persona top 5")) is False
    _set_command_settings(monkeypatch, chat_ids="-3784999585")
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "")
    assert _filter(_FakeFilterMessage("persona top 5")) is False