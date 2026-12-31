from __future__ import annotations

import asyncio
import importlib
import json
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text

from aiogram.enums import ParseMode
from aiogram.types import Chat, Message, User

from assistant_tools.history import archive_message, get_discussion_context
router_mod = importlib.import_module("bot.group_commands.router")
from bot.group_commands.opinion import generate_contextual_opinion
from bot.group_commands.router import GroupCommandFilter, handle_group_command
from bot.group_commands.trigger import is_opinion_trigger, parse_trigger
from config import settings


@pytest.fixture
def history_db(db):
    db.execute(
        text(
            "CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts "
            "USING fts5(normalized_text, tokenize='unicode61')"
        )
    )
    db.commit()
    return db


def _arch(db, mid, text_value, *, ts_minute=0, **kw):
    return archive_message(
        -1001,
        mid,
        sender_id=kw.pop("sender_id", 101),
        sender_username=kw.pop("username", "alice"),
        sender_display_name=kw.pop("name", "Alice"),
        text=text_value,
        timestamp=datetime(2026, 1, 1, 10, ts_minute),
        db=db,
        **kw,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Persona?",
        "persona?",
        "Persona؟",
        "پرسونا؟",
        "Persona, what is your opinion?",
        "Persona, what do you think?",
        "پرسونا، نظرت چیه؟",
        "پرسونا، تو چی فکر می‌کنی؟",
        "  Persona   ?  ",
        "Persona, what's your opinion on this?",
        "پُرسونا؟",
        "پرسونا، what is your opinion?",
        "Persona, نظرت چیه؟",
        "Persona, what is your opinion about gasoline prices?",
        "پرسونا، نظرت درباره قیمت بنزین چیه؟",
    ],
)
def test_opinion_trigger_variations(text):
    assert is_opinion_trigger(text, bot_username="") is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "/persona?",
        "/start@PersonaBot",
        "I talked about Persona yesterday",
        "We discussed persona in class?",
        "سلام پرسونا",
        "my persona top 5",
        "personality?",
        "persona is a bot?",
        "persona top 5 songs",
        "persona, find messages about gasoline",
    ],
)
def test_non_opinion_or_unrelated_messages(text):
    trigger = parse_trigger(text, bot_username="")
    assert not (trigger is not None and trigger.is_opinion)


def test_configured_bot_username_and_telegram_mentions():
    assert is_opinion_trigger("@PersonaBot?", bot_username="PersonaBot") is True
    assert (
        is_opinion_trigger("@personabot, what do you think?", bot_username="PersonaBot")
        is True
    )
    assert is_opinion_trigger("Persona? @PersonaBot", bot_username="PersonaBot") is True
    assert is_opinion_trigger("@OtherBot?", bot_username="PersonaBot") is False
    assert is_opinion_trigger("@persona top 5", bot_username="") is False
    assert is_opinion_trigger("/persona?", bot_username="PersonaBot") is False


def test_other_slash_command_after_trigger_not_matched():
    assert parse_trigger("Persona /summary", bot_username="") is None
    assert parse_trigger("@PersonaBot /summary", bot_username="PersonaBot") is None


def test_discussion_context_reply_chain_nested_and_deduped(history_db):
    db = history_db
    _arch(db, 10, "Should gasoline prices increase?", ts_minute=0)
    _arch(db, 11, "No, I don't agree with this argument.", ts_minute=1, reply_to_message_id=10)
    _arch(db, 12, "Why not?", ts_minute=2, reply_to_message_id=10)
    _arch(db, 13, "Because supply is stable.", ts_minute=3, reply_to_message_id=11)
    _arch(db, 14, "Persona?", ts_minute=4, reply_to_message_id=12)
    # unrelated discussion nearby
    _arch(db, 15, "Anyone watching the match tonight?", ts_minute=5)

    ctx = get_discussion_context(-1001, 14, max_messages=50, db=db)
    assert ctx["success"]
    ids = [m["message_id"] for m in ctx["messages"]]
    assert ids == sorted(ids)
    assert {10, 11, 12, 13, 14} <= set(ids)
    assert len(ids) == len(set(ids))
    assert ctx["incomplete_context"] is False
    assert ctx["context_complete"] is True
    assert ctx["trigger_message"]["message_id"] == 14
    assert ctx["related_reply_message_ids"]


def test_discussion_context_missing_parent_is_explicit(history_db):
    db = history_db
    _arch(db, 30, "Persona?", ts_minute=10, reply_to_message_id=999)
    ctx = get_discussion_context(-1001, 30, db=db)
    assert ctx["success"]
    assert ctx["incomplete_context"] is True
    assert ctx["context_complete"] is False
    assert ctx["missing_parent_message_ids"] == [999]
    assert 999 in ctx["missing_message_ids"]
    assert any("999" in reason for reason in ctx["incomplete_reasons"])


def test_discussion_context_topic_and_recent_without_reply(history_db):
    db = history_db
    _arch(db, 40, "Gasoline prices could rise next month.", ts_minute=0)
    _arch(db, 41, "The match was boring last night.", ts_minute=1)
    _arch(db, 42, "Gasoline supply and prices are the main topic.", ts_minute=2)
    _arch(db, 43, "Persona, what is your opinion about gasoline prices?", ts_minute=3)
    ctx = get_discussion_context(-1001, 43, max_messages=50, db=db)
    assert ctx["success"]
    ids = [m["message_id"] for m in ctx["messages"]]
    assert 43 in ids and 42 in ids and 40 in ids
    assert "gasoline" in ctx["search_terms"]
    assert ids == sorted(ids)


def test_discussion_context_strict_max_messages_and_lookback(history_db):
    db = history_db
    for mid in range(1, 21):
        _arch(db, mid, f"message {mid}", ts_minute=mid)
    ctx = get_discussion_context(-1001, 20, max_messages=4, include_reply_chain=False, db=db)
    assert ctx["success"]
    assert ctx["message_count"] <= 4
    assert len(ctx["messages"]) <= 4
    assert ctx["max_messages"] == 4

    ctx2 = get_discussion_context(-1001, 20, max_messages=500, db=db)
    assert ctx2["max_messages"] == 100
    assert ctx2["message_count"] <= 100


def test_discussion_context_trigger_missing_is_incomplete(history_db):
    db = history_db
    _arch(db, 50, "some recent context", ts_minute=1)
    ctx = get_discussion_context(-1001, 777, db=db)
    assert ctx["success"]
    assert ctx["incomplete_context"] is True
    assert ctx["trigger_message"] is None
    assert ctx["message_count"] >= 1


def test_opinion_generation_passes_context_and_rules(monkeypatch):
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    calls = []

    def handler(request: httpx.Request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "I think prices may rise because supply is tight."}}]},
        )

    context = {
        "success": True,
        "messages": [
            {
                "message_id": 1,
                "reply_to_message_id": None,
                "sender_display_name": "Alice",
                "sender_username": "alice",
                "timestamp": "2026-01-01T10:00:00Z",
                "text": "Gasoline prices are rising.",
                "message_type": "text",
            }
        ],
        "message_count": 1,
        "incomplete_context": False,
        "incomplete_reasons": [],
        "missing_message_ids": [],
        "notes": [],
    }

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await generate_contextual_opinion(
                "Persona, what is your opinion?",
                chat_id=-1001,
                message_id=2,
                language_hint="en",
                context=context,
                client=client,
            )

    answer = asyncio.run(run())
    assert "prices" in answer
    assert len(calls) == 1
    system = calls[0]["messages"][0]["content"]
    for phrase in (
        "reasoned opinion",
        "blindly agree",
        "different viewpoints",
        "contradictions",
        "insufficient",
        "clarification",
        "facts stated",
    ):
        assert phrase.lower() in system.lower()
    user_payload = json.loads(calls[0]["messages"][1]["content"])
    assert user_payload["discussion_context"]["messages"][0]["message_id"] == 1


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def __call__(self, method, **kwargs):
        self.sent.append(
            {
                "chat_id": getattr(method, "chat_id", None),
                "text": getattr(method, "text", None),
                "reply_to_message_id": getattr(method, "reply_to_message_id", None),
                "reply_parameters": getattr(method, "reply_parameters", None),
                "parse_mode": getattr(method, "parse_mode", None),
            }
        )
        return None

    async def send_chat_action(self, chat_id, action):
        return None


def _message(text, bot, *, mid=77, chat_id=-3784999585, chat_type="supergroup", reply_to=None):
    return Message(
        message_id=mid,
        date=datetime.now(),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=987654, is_bot=False, first_name="Tester"),
        text=text,
        reply_to_message=reply_to,
    ).as_(bot)


def _configure(monkeypatch):
    monkeypatch.setattr(settings, "group_commands_enabled", True)
    monkeypatch.setattr(settings, "group_commands_chat_ids", "-3784999585")
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "group_commands_user_cooldown_sec", 0)
    router_mod._handled_events.clear()


def test_opinion_handler_replies_to_trigger_and_dedups_update(monkeypatch):
    _configure(monkeypatch)
    seen = {}

    def fake_archive(message):
        seen["archived"] = message.message_id
        return {"success": True}

    async def fake_generate(trigger_text, *, chat_id, message_id, language_hint):
        seen.update(
            trigger=trigger_text,
            chat_id=chat_id,
            message_id=message_id,
            lang=language_hint,
        )
        return "My reasoned opinion."

    monkeypatch.setattr("assistant_tools.history.archive_aiogram_message", fake_archive)
    monkeypatch.setattr(router_mod, "generate_contextual_opinion", fake_generate)

    bot = _FakeBot()
    parent = Message(
        message_id=55,
        date=datetime.now(),
        chat=Chat(id=-3784999585, type="supergroup"),
        from_user=User(id=111, is_bot=False, first_name="Parent"),
        text="original discussion",
    ).as_(bot)
    message = _message("Persona?", bot, mid=88, reply_to=parent)
    update = SimpleNamespace(update_id=12345)

    asyncio.run(handle_group_command(message, update=update))
    # Same Telegram update processed again must not send a duplicate reply.
    asyncio.run(handle_group_command(message, update=update))

    assert seen == {
        "archived": 88,
        "trigger": "Persona?",
        "chat_id": -3784999585,
        "message_id": 88,
        "lang": "en",
    }
    assert len(bot.sent) == 1
    assert bot.sent[0]["text"] == "My reasoned opinion."
    assert bot.sent[0]["reply_parameters"].message_id == 88
    assert bot.sent[0]["parse_mode"] == ParseMode.HTML


def test_private_dm_opinion_allowed_but_regular_command_not(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(settings, "group_commands_chat_ids", "")
    bot = _FakeBot()
    dm = _message("Persona?", bot, mid=91, chat_id=12345, chat_type="private")
    assert asyncio.run(GroupCommandFilter()(dm)) is True
    regular_dm = _message("persona top 5", bot, mid=92, chat_id=12345, chat_type="private")
    assert asyncio.run(GroupCommandFilter()(regular_dm)) is False
