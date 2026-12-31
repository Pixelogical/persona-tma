from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from assistant_tools.topics import (
    DEFAULT_TOPIC_RATING,
    create_topic_record,
    format_topic_history,
    generate_topics,
    get_topic_history,
    normalize_topic_rating,
    parse_topic_rating_number,
    set_topic_rating,
)
from config import settings
from models import TopicRating, User


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1", 1),
        ("5", 5),
        ("0.1", 1),
        ("8", 5),
        ("3.2", 3),
        ("۳.۲", 3),
        ("۴", 4),
        ("۵", 5),
        ("۳٫۷", 4),
        ("0", 1),
        ("-2", 1),
        ("4.6", 5),
        ("١٢", 5),
    ],
)
def test_parse_topic_rating_numbers_rounds_and_clamps(text, expected):
    assert parse_topic_rating_number(text) == expected


@pytest.mark.parametrize(
    "value, expected",
    [("0.1", 1), ("8", 5), ("3.2", 3), ("3.5", 4), (-2, 1)],
)
def test_normalize_topic_rating_rounds_and_clamps(value, expected):
    assert normalize_topic_rating(value) == expected


@pytest.mark.parametrize(
    "text",
    ["", "hello", "5 stars", "3.2.1", "abc5", "rate 5", "5 6", None],
)
def test_parse_topic_rating_ignores_non_standalone_numbers(text):
    assert parse_topic_rating_number(text) is None


def test_set_topic_rating_upserts_and_averages_with_default(db):
    user1 = User(id=1, first_name="A", points=0)
    user2 = User(id=2, first_name="B", points=0)
    db.add_all([user1, user2])
    db.commit()
    topic = create_topic_record(
        -1001,
        status="pinned",
        title="Rated Topic",
        content="Rated content",
        telegram_message_id=501,
        db=db,
    )

    default = get_topic_history(db=db)[0]
    assert default["rating"] == DEFAULT_TOPIC_RATING == 3.0
    assert default["rating_count"] == 0

    first = set_topic_rating(topic["id"], 1, "8", db=db)
    assert first["value"] == 5
    assert first["rating"] == 5.0 and first["rating_count"] == 1
    second = set_topic_rating(topic["id"], 2, "3.2", db=db)
    assert second["value"] == 3
    assert second["rating"] == 4.0 and second["rating_count"] == 2

    updated = set_topic_rating(topic["id"], 1, "۰.۱", db=db)
    assert updated["value"] == 1
    assert updated["updated"] is True
    assert updated["rating"] == 2.0 and updated["rating_count"] == 2
    ratings = list(db.scalars(select(TopicRating)).all())
    assert len(ratings) == 2


def test_topic_history_and_prompt_include_ratings_and_default(db, monkeypatch):
    user = User(id=7, first_name="Rater", points=0)
    db.add(user)
    db.commit()
    rated = create_topic_record(
        -1001,
        status="pinned",
        title="Loved Topic",
        content="A deeply loved discussion.",
        db=db,
    )
    create_topic_record(
        -1001,
        status="pinned",
        title="Unrated Topic",
        content="A topic nobody rated yet.",
        db=db,
    )
    set_topic_rating(rated["id"], 7, 5, db=db)

    history = get_topic_history(db=db)
    by_title = {item["title"]: item for item in history}
    assert by_title["Loved Topic"]["rating"] == 5.0
    assert by_title["Loved Topic"]["rating_count"] == 1
    assert by_title["Unrated Topic"]["rating"] == 3.0
    assert by_title["Unrated Topic"]["rating_count"] == 0

    rendered = format_topic_history(history)
    assert "User rating: 5/5 (1 user rating)" in rendered
    assert "User rating: 3/5 (default, no user ratings yet)" in rendered

    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "topic_generation_prompt", "")
    monkeypatch.setattr(settings, "topic_generation_prompt_file", "prompts/topic_generation.txt")
    calls = []

    def handler(request: httpx.Request):
        import json

        calls.append(json.loads(request.content))
        content = json.dumps(
            {"topics": [{"title": "Fresh", "content": "A brand new topic.", "category": None}]}
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await generate_topics(db=db, client=client)

    assert asyncio.run(run())[0]["title"] == "Fresh"
    system_prompt = calls[0]["messages"][0]["content"]
    assert "User rating: 5/5 (1 user rating)" in system_prompt
    assert "User rating: 3/5 (default, no user ratings yet)" in system_prompt
    assert "Ratings above 3" in system_prompt


class _FakeBot:
    def __init__(self):
        self.reactions = []

    async def __call__(self, method, **kwargs):
        self.reactions.append(method)
        return True


def _make_reply_message(text, *, reply_to_id, chat_id=-1001, user_id=42):
    from aiogram.types import Chat, Message, User as TgUser

    target = Message(
        message_id=reply_to_id,
        date=datetime.now(),
        chat=Chat(id=chat_id, type="supergroup"),
        from_user=TgUser(id=999, is_bot=True, first_name="PersonaBot"),
        text="Topic body",
    )
    return Message(
        message_id=reply_to_id + 1,
        date=datetime.now(),
        chat=Chat(id=chat_id, type="supergroup"),
        from_user=TgUser(id=user_id, is_bot=False, first_name="Tester"),
        text=text,
        reply_to_message=target,
    )


def test_reply_to_bot_topic_rates_it_in_persian_and_english(db, monkeypatch):
    import bot.handlers as handlers

    monkeypatch.setattr(settings, "search_type", 0)
    monkeypatch.setattr(settings, "persona_chat_id", -1001)
    monkeypatch.setattr(handlers, "SessionLocal", lambda: db)
    topic = create_topic_record(
        -1001,
        status="pinned",
        title="Topic To Rate",
        content="Content",
        telegram_message_id=700,
        db=db,
    )
    bot = _FakeBot()

    message = _make_reply_message("۴.۶", reply_to_id=700).as_(bot)
    asyncio.run(handlers.reply_to_song(message))
    db.expire_all()
    rating = db.scalar(select(TopicRating).where(TopicRating.topic_id == topic["id"]))
    assert rating is not None and rating.value == 5
    assert rating.user_id == 42

    message2 = _make_reply_message("3.2", reply_to_id=700, user_id=43).as_(bot)
    asyncio.run(handlers.reply_to_song(message2))
    db.expire_all()
    ratings = list(
        db.scalars(
            select(TopicRating)
            .where(TopicRating.topic_id == topic["id"])
            .order_by(TopicRating.user_id)
        ).all()
    )
    assert [(r.user_id, r.value) for r in ratings] == [(42, 5), (43, 3)]


def test_number_reply_to_non_topic_message_does_not_rating(db, monkeypatch):
    import bot.handlers as handlers

    monkeypatch.setattr(settings, "search_type", 0)
    monkeypatch.setattr(settings, "persona_chat_id", -1001)
    monkeypatch.setattr(handlers, "SessionLocal", lambda: db)
    bot = _FakeBot()
    message = _make_reply_message("5", reply_to_id=888).as_(bot)
    asyncio.run(handlers.reply_to_song(message))
    db.expire_all()
    assert list(db.scalars(select(TopicRating)).all()) == []
