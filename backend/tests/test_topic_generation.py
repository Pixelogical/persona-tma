from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from assistant_tools.topics import (
    TopicGenerationError,
    TopicValidationError,
    create_topic_record,
    generate_topics,
    get_topic_history,
    load_topic_prompt_template,
    render_topic_prompt,
    topic_similarity,
    validate_generated_topics,
)
from bot.group_commands.topic_intent import detect_topic_intent
from bot.topic_scheduler import (
    process_due_topics,
    process_topic_by_id,
    recover_stale_topics,
    request_topic_on_demand,
    scheduled_date_if_due,
    topic_local_now,
)
from config import settings
from models import Topic


class FakeBot:
    def __init__(self):
        self.id = 999
        self.sent = []
        self.pins = []
        self.members = []
        self.fail_send = False
        self.fail_pin = False
        self.status = "administrator"
        self.can_pin_messages = True
        self._next_id = 500

    async def send_message(self, chat_id, text, **kwargs):
        if self.fail_send:
            raise RuntimeError("telegram send failed")
        self.sent.append({"chat_id": chat_id, "text": text, "kwargs": kwargs})
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    async def get_chat_member(self, chat_id, user_id):
        self.members.append((chat_id, user_id))
        return SimpleNamespace(
            status=self.status, can_pin_messages=self.can_pin_messages
        )

    async def pin_chat_message(self, chat_id, message_id, disable_notification=False):
        if self.fail_pin:
            raise RuntimeError("telegram pin failed")
        self.pins.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "disable_notification": disable_notification,
            }
        )
        return True


def _llm_handler(responses, calls=None):
    iterator = iter(responses)

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        if calls is not None:
            calls.append(body)
        item = next(iterator)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, dict):
            content = json.dumps(item, ensure_ascii=False)
        else:
            content = str(item)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}
        )

    return handler


def _topic_json(title, content, category=None):
    return {"topics": [{"title": title, "content": content, "category": category}]}


def _configure(monkeypatch, **overrides):
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "topic_generation_enabled", True)
    monkeypatch.setattr(settings, "topic_generation_time", "08:00")
    monkeypatch.setattr(settings, "topic_generation_timezone", "Asia/Tehran")
    monkeypatch.setattr(settings, "topic_generation_chat_id", -1001)
    monkeypatch.setattr(settings, "topic_generation_prompt", "")
    monkeypatch.setattr(settings, "topic_generation_prompt_file", "prompts/topic_generation.txt")
    monkeypatch.setattr(settings, "topic_generation_max_history", 200)
    monkeypatch.setattr(settings, "topic_generation_default_count", 1)
    for key, value in overrides.items():
        monkeypatch.setattr(settings, key, value)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Prompt, history, validation, similarity
# ---------------------------------------------------------------------------

def test_prompt_placeholders_and_structured_history(tmp_path, monkeypatch):
    template = (
        "N={{NUMBER}} R={{REQUESTED_TOPIC}} "
        "A={{ADDITIONAL_INSTRUCTIONS}}\nP={{PREVIOUS_TOPICS}}"
    )
    rendered = render_topic_prompt(
        template,
        number=2,
        requested_topic="MBTI",
        additional_instructions="length: short",
        previous_topics=[
            {"id": 1, "title": "Old Title", "content": "Old Content", "category": "x"}
        ],
    )
    assert "N=2" in rendered
    assert "R=MBTI" in rendered
    assert "A=length: short" in rendered
    assert "Old Title" in rendered and "Old Content" in rendered
    assert "PREVIOUS TOPIC 1" in rendered

    default = load_topic_prompt_template()
    for placeholder in (
        "{{NUMBER}}",
        "{{REQUESTED_TOPIC}}",
        "{{PREVIOUS_TOPICS}}",
        "{{ADDITIONAL_INSTRUCTIONS}}",
    ):
        assert placeholder in default


def test_history_retrieval_limit_content_and_recency(db, monkeypatch):
    for i in range(1, 8):
        create_topic_record(
            -1001,
            source="user_requested",
            status="pinned",
            title=f"Title {i}",
            content=f"Unique topic content number {i} about item{i}",
            db=db,
        )
    history = get_topic_history(max_history=3, db=db)
    assert len(history) == 3
    assert history[0]["title"] == "Title 7"
    assert {h["title"] for h in history} <= {f"Title {i}" for i in range(1, 8)}
    assert all(h["content"] for h in history)

    monkeypatch.setattr(settings, "topic_generation_max_history", 2)
    configured = get_topic_history(db=db)
    assert len(configured) == 2
    assert configured[0]["title"] == "Title 7"


def test_structured_output_validation():
    valid = validate_generated_topics(
        _topic_json("Title", "Content", "psychology"), expected_count=1
    )
    assert valid == [{"title": "Title", "content": "Content", "category": "psychology"}]

    for bad in (
        "not json",
        {"topics": []},
        {"topics": [{"title": "", "content": "x"}]},
        {"topics": [{"title": "x", "content": "  "}]},
        {"topics": [{"title": "x", "content": "y", "category": 123}]},
    ):
        with pytest.raises(TopicValidationError):
            validate_generated_topics(bad, expected_count=1)

    with pytest.raises(TopicValidationError):
        validate_generated_topics(_topic_json("t", "c"), expected_count=2)


def test_similarity_detects_rephrased_duplicate_but_not_broad_category():
    old = {
        "title": "MBTI and introverts at work",
        "content": "How do introverted team members recharge and communicate in a busy workplace?",
    }
    duplicate = {
        "title": "Introverted employees at the office",
        "content": "How can introverted team members recharge and communicate in a busy workplace?",
    }
    different_same_category = {
        "title": "MBTI and decision making",
        "content": "Do thinking and feeling preferences change how people choose between career paths?",
    }
    assert topic_similarity(old, duplicate) >= 0.55
    assert topic_similarity(old, different_same_category) < 0.4


def test_generate_topics_llm_failure_validation_and_history_injection(db, monkeypatch):
    _configure(monkeypatch)
    create_topic_record(
        -1001,
        source="scheduled",
        status="pinned",
        title="Previous Gasoline Topic",
        content="A long discussion about gasoline price increases and supply.",
        db=db,
    )
    calls = []
    responses = [
        {"topics": [{"title": "", "content": "invalid"}]},
        _topic_json("Fresh Topic", "A completely new topic about space exploration."),
    ]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses, calls))
        ) as client:
            return await generate_topics(
                requested_topic="science",
                additional_instructions="style: serious",
                client=client,
                db=db,
            )

    result = _run(run())
    assert result[0]["title"] == "Fresh Topic"
    assert len(calls) == 2
    system_prompt = calls[0]["messages"][0]["content"]
    assert "Previous Gasoline Topic" in system_prompt
    assert "gasoline price increases" in system_prompt
    assert "science" in system_prompt
    assert "style: serious" in system_prompt

    monkeypatch.setattr(settings, "group_commands_llm_api_key", "")
    with pytest.raises(TopicGenerationError):
        _run(generate_topics(db=db))


# ---------------------------------------------------------------------------
# Intent detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text, kind, subject, constraint",
    [
        ("پرسونا یه موضوع بده", "general", "", ""),
        ("پرسونا یه موضوع جدید بده", "general", "", ""),
        ("Persona, give us a topic.", "general", "", ""),
        ("پرسونا موضوعو عوض کن", "change", "", ""),
        ("پرسونا موضوع را عوض کن", "change", "", ""),
        ("پرسونا یه موضوع دیگه بده", "change", "", ""),
        ("Persona, change the topic.", "change", "", ""),
        ("پرسونا یه موضوع در مورد mbti بده", "subject", "mbti", ""),
        ("پرسونا یه موضوع جنسیتی کوتاه بگو", "subject", "جنسیتی", "length: short"),
        ("پرسونا درباره روابط یه موضوع بده", "subject", "روابط", ""),
        ("Persona, give us a topic about psychology.", "subject", "psychology", ""),
        ("یه موضوع جدید بده", "general", "", ""),
        ("موضوعو عوض کن", "change", "", ""),
    ],
)
def test_topic_intent_detection(text, kind, subject, constraint):
    intent = detect_topic_intent(text)
    assert intent is not None
    assert intent.kind == kind
    assert intent.requested_topic == subject
    if constraint:
        assert constraint in intent.additional_instructions


@pytest.mark.parametrize(
    "text",
    [
        "این موضوع جالبه",
        "پرسونا درباره این موضوع چی فکر می‌کنی؟",
        "my persona top 5",
        "Persona, what is your opinion on this topic?",
        "/topic",
    ],
)
def test_ordinary_topic_mentions_not_requests(text):
    assert detect_topic_intent(text) is None


# ---------------------------------------------------------------------------
# Scheduler, timezone, duplicate prevention, publishing/pinning
# ---------------------------------------------------------------------------

def test_scheduled_time_and_timezone_handling(db, monkeypatch):
    _configure(monkeypatch, topic_generation_time="08:00", topic_generation_timezone="Asia/Tehran")
    # 04:29 UTC = 07:59 Tehran -> not due
    assert scheduled_date_if_due(datetime(2026, 1, 1, 4, 29)) is None
    # 04:30 UTC = 08:00 Tehran -> due for the local date
    assert scheduled_date_if_due(datetime(2026, 1, 1, 4, 30)) == "2026-01-01"
    # Same instant is 08:30 UTC -> not due when timezone is UTC
    monkeypatch.setattr(settings, "topic_generation_timezone", "UTC")
    assert scheduled_date_if_due(datetime(2026, 1, 1, 4, 30)) is None
    assert scheduled_date_if_due(datetime(2026, 1, 1, 8, 0)) == "2026-01-01"
    assert topic_local_now(datetime(2026, 1, 1, 8, 0)).hour == 8


def test_scheduled_generation_publish_pin_and_duplicate_prevention(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    calls = []
    responses = [
        _topic_json("موضوع قیمت بنزین", "نظر شما درباره افزایش قیمت بنزین چیست؟", "اقتصاد")
    ]

    async def run_tick(now):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses, calls))
        ) as client:
            return await process_due_topics(now=now, bot=bot, client=client, db=db)

    # Before 08:00 Tehran: no generation.
    res0 = _run(run_tick(datetime(2026, 1, 1, 4, 0)))
    assert res0["scheduled_date"] is None
    assert calls == [] and bot.sent == []

    # At 08:00 Tehran: generate, save, publish, silently pin.
    res1 = _run(run_tick(datetime(2026, 1, 1, 4, 30)))
    assert res1["scheduled_date"] == "2026-01-01"
    assert len(calls) == 1
    assert len(bot.sent) == 1
    text = bot.sent[0]["text"]
    assert "موضوع قیمت بنزین" in text
    assert "نظر شما درباره افزایش قیمت بنزین چیست؟" in text
    assert "{" not in text and "topics" not in text
    assert len(bot.pins) == 1
    assert bot.pins[0]["message_id"] == 501
    assert bot.pins[0]["disable_notification"] is True

    row = db.scalar(select(Topic).where(Topic.scheduled_date == "2026-01-01"))
    assert row is not None
    assert row.source == "scheduled"
    assert row.title == "موضوع قیمت بنزین"
    assert row.content == "نظر شما درباره افزایش قیمت بنزین چیست؟"
    assert row.status == "pinned"
    assert row.telegram_message_id == 501
    assert row.published_at is not None and row.pinned_at is not None

    # Second tick on the same date must not generate or publish again.
    res2 = _run(run_tick(datetime(2026, 1, 1, 5, 0)))
    assert len(calls) == 1
    assert len(bot.sent) == 1
    assert len(bot.pins) == 1
    assert db.scalar(select(func.count()).select_from(Topic)) == 1


def test_pin_failure_preserves_publication_and_retries_without_resending(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    bot.fail_pin = True
    calls = []
    responses = [_topic_json("Topic Title", "Full topic content to publish.")]

    async def run_tick(now):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses, calls))
        ) as client:
            return await process_due_topics(now=now, bot=bot, client=client, db=db)

    _run(run_tick(datetime(2026, 1, 1, 4, 30)))
    row = db.scalar(select(Topic))
    assert row.status == "pin_failed"
    assert row.telegram_message_id == 501
    assert row.published_at is not None
    assert row.pinned_at is None
    assert row.pin_error and "pin failed" in row.pin_error
    assert len(bot.sent) == 1
    assert len(calls) == 1

    bot.fail_pin = False
    _run(run_tick(datetime(2026, 1, 1, 5, 0)))
    db.expire_all()
    row = db.scalar(select(Topic))
    assert row.status == "pinned"
    assert row.pinned_at is not None
    assert row.pin_error is None
    assert len(bot.sent) == 1  # no duplicate publication
    assert len(calls) == 1  # no new generation because pinning failed
    assert len(bot.pins) == 1
    assert bot.pins[0]["disable_notification"] is True


def test_pin_permission_verification_blocks_pin(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    bot.status = "member"
    responses = [_topic_json("T", "C")]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses))
        ) as client:
            await process_due_topics(
                now=datetime(2026, 1, 1, 4, 30), bot=bot, client=client, db=db
            )

    _run(run())
    row = db.scalar(select(Topic))
    assert row.status == "pin_failed"
    assert row.telegram_message_id == 501
    assert "administrator" in (row.pin_error or "")
    assert bot.pins == []


def test_send_failure_does_not_mark_published_and_retry_sends_once(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    bot.fail_send = True
    calls = []
    responses = [_topic_json("Send Fail Topic", "Content for send failure test.")]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses, calls))
        ) as client:
            await process_due_topics(
                now=datetime(2026, 1, 1, 4, 30), bot=bot, client=client, db=db
            )
            row = db.scalar(select(Topic))
            assert row.status == "publish_failed"
            assert row.published_at is None
            assert row.telegram_message_id is None
            assert row.publish_error and "send failed" in row.publish_error
            assert bot.sent == []
            bot.fail_send = False
            await process_topic_by_id(row.id, bot=bot, client=client, db=db)

    _run(run())
    db.expire_all()
    row = db.scalar(select(Topic))
    assert row.status == "pinned"
    assert row.published_at is not None
    assert len(bot.sent) == 1
    assert len(bot.pins) == 1
    assert len(calls) == 1


def test_llm_failure_records_generation_failure_without_publication(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    calls = [_topic_json("Unused", "Unused"), _topic_json("Unused 2", "Unused 2")]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(["not-json", "still-not-json"], calls))
        ) as client:
            return await process_due_topics(
                now=datetime(2026, 1, 1, 4, 30), bot=bot, client=client, db=db
            )

    _run(run())
    row = db.scalar(select(Topic))
    assert row.status == "generation_failed"
    assert row.generation_error
    assert bot.sent == [] and bot.pins == []


def test_recovery_after_restart_publishes_generated_without_regenerating(db, monkeypatch):
    _configure(monkeypatch)
    row = create_topic_record(
        -1001,
        source="user_requested",
        status="generated",
        title="Persisted Title",
        content="Persisted content from before restart.",
        db=db,
    )

    async def failing_handler(request):
        raise AssertionError("LLM must not be called when topic is already generated")

    bot = FakeBot()

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(failing_handler)
        ) as client:
            await process_due_topics(
                now=datetime(2026, 1, 1, 2, 0), bot=bot, client=client, db=db
            )

    _run(run())
    db.expire_all()
    saved = db.get(Topic, row["id"])
    assert saved.status == "pinned"
    assert saved.telegram_message_id == 501
    assert len(bot.sent) == 1
    assert len(bot.pins) == 1


def test_recover_stale_transient_states(db):
    gen = create_topic_record(-1001, status="generating", db=db)
    pub = create_topic_record(-1001, status="publishing", title="t", content="c", db=db)
    pinned = create_topic_record(
        -1001, status="pinning", title="t2", content="c2", telegram_message_id=77, db=db
    )
    old = datetime.utcnow() - timedelta(hours=1)
    for tid in (gen["id"], pub["id"], pinned["id"]):
        row = db.get(Topic, tid)
        row.updated_at = old
    db.commit()
    res = recover_stale_topics(now=datetime.utcnow(), stale_after_sec=60, db=db)
    assert res["success"]
    db.expire_all()
    assert db.get(Topic, gen["id"]).status == "pending"
    assert db.get(Topic, pub["id"]).status == "publish_failed"
    assert db.get(Topic, pinned["id"]).status == "published"


# ---------------------------------------------------------------------------
# On-demand requests, subject/change, concurrency
# ---------------------------------------------------------------------------

def test_on_demand_subject_request_saves_and_publishes(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    calls = []
    intent = detect_topic_intent("پرسونا یه موضوع در مورد mbti بده")
    assert intent.kind == "subject" and intent.requested_topic == "mbti"
    responses = [
        _topic_json(
            "MBTI و روابط کاری",
            "چطور تیپ‌های شخصیتی روی همکاری گروهی اثر می‌گذارند؟",
            "psychology",
        )
    ]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses, calls))
        ) as client:
            return await request_topic_on_demand(
                intent, chat_id=-1001, requested_by_user_id=42, bot=bot, client=client, db=db
            )

    result = _run(run())
    assert result["success"] and result["published"] and result["pinned"]
    row = db.scalar(select(Topic))
    assert row.source == "user_requested"
    assert row.requested_by_user_id == 42
    assert row.requested_subject == "mbti"
    assert row.title == "MBTI و روابط کاری"
    assert row.content.startswith("چطور")
    assert row.category == "psychology"
    assert row.status == "pinned"
    assert row.telegram_message_id == 501
    assert len(bot.sent) == 1 and len(bot.pins) == 1
    assert "mbti" in calls[0]["messages"][0]["content"]
    assert bot.pins[0]["disable_notification"] is True


def test_on_demand_change_topic_preserves_old_and_avoids_current(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    # First current published topic
    create_topic_record(
        -1001,
        source="scheduled",
        status="pinned",
        title="Current Topic",
        content="Should gasoline prices increase because supply is tight?",
        telegram_message_id=100,
        published_at=datetime.utcnow(),
        pinned_at=datetime.utcnow(),
        db=db,
    )
    calls = []
    intent = detect_topic_intent("پرسونا موضوعو عوض کن")
    assert intent.kind == "change"
    responses = [
        _topic_json("Fresh Different Topic", "A brand new discussion about space telescopes.")
    ]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses, calls))
        ) as client:
            return await request_topic_on_demand(
                intent, chat_id=-1001, requested_by_user_id=7, bot=bot, client=client, db=db
            )

    result = _run(run())
    assert result["success"] and result["published"] and result["pinned"]
    rows = list(db.scalars(select(Topic).order_by(Topic.id.asc())).all())
    assert len(rows) == 2
    assert rows[0].title == "Current Topic"  # old topic preserved
    assert rows[1].change_requested is True
    assert rows[1].title == "Fresh Different Topic"
    prompt = calls[0]["messages"][0]["content"]
    assert "Current Topic" in prompt
    assert "Should gasoline prices increase" in prompt
    assert "change the current topic" in prompt.lower()


def test_on_demand_rejects_similar_topic_retry(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    create_topic_record(
        -1001,
        source="scheduled",
        status="pinned",
        title="Gasoline Price Debate",
        content="Will gasoline prices increase next month because supply is tight?",
        db=db,
    )
    calls = []
    intent = detect_topic_intent("پرسونا یه موضوع بده")
    responses = [
        _topic_json(
            "Gasoline Prices Next Month",
            "Will gasoline prices increase next month because supply is tight?",
        ),
        _topic_json("Ocean Exploration", "What should we prioritize in deep ocean exploration?"),
    ]

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_llm_handler(responses, calls))
        ) as client:
            return await request_topic_on_demand(
                intent, chat_id=-1001, bot=bot, client=client, db=db
            )

    result = _run(run())
    assert result["success"] and result["published"]
    assert result["topic"]["title"] == "Ocean Exploration"
    assert len(calls) == 2
    assert len(bot.sent) == 1


def test_concurrent_on_demand_requests_serialized_and_both_saved(db, monkeypatch):
    _configure(monkeypatch)
    bot = FakeBot()
    calls = []

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        calls.append(body)
        index = len(calls)
        if index == 1:
            content = _topic_json(
                "Concurrent Topic One",
                "A discussion about remote work culture and team trust.",
            )
        else:
            # second request must already see the first topic in history
            content = _topic_json(
                "Concurrent Topic Two",
                "A discussion about urban gardening and neighborhood food sharing.",
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(content)}}]}
        )

    intent = detect_topic_intent("پرسونا یه موضوع بده")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await asyncio.gather(
                request_topic_on_demand(
                    intent, chat_id=-1001, requested_by_user_id=1, bot=bot, client=client, db=db
                ),
                request_topic_on_demand(
                    intent, chat_id=-1001, requested_by_user_id=2, bot=bot, client=client, db=db
                ),
            )

    results = _run(run())
    assert all(r["success"] and r["published"] and r["pinned"] for r in results)
    rows = list(db.scalars(select(Topic).order_by(Topic.id.asc())).all())
    assert len(rows) == 2
    assert {r.title for r in rows} == {"Concurrent Topic One", "Concurrent Topic Two"}
    assert len(bot.sent) == 2 and len(bot.pins) == 2
    assert "Concurrent Topic One" in calls[1]["messages"][0]["content"]


# ---------------------------------------------------------------------------
# Telegram handler / filter integration
# ---------------------------------------------------------------------------

class _HandlerBot:
    def __init__(self):
        self.sent = []
        self.actions = []

    async def __call__(self, method, **kwargs):
        self.sent.append(
            {
                "chat_id": getattr(method, "chat_id", None),
                "text": getattr(method, "text", None),
                "reply_parameters": getattr(method, "reply_parameters", None),
                "parse_mode": getattr(method, "parse_mode", None),
            }
        )
        return None

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, action))


def test_filter_accepts_topic_requests_and_rejects_ordinary_mentions(monkeypatch):
    import importlib
    from aiogram.types import Chat, Message, User
    from bot.group_commands.router import GroupCommandFilter

    _configure(monkeypatch)
    monkeypatch.setattr(settings, "group_commands_enabled", True)
    monkeypatch.setattr(settings, "group_commands_chat_ids", "-1001")
    bot = _HandlerBot()

    def msg(text):
        return Message(
            message_id=10,
            date=datetime.now(),
            chat=Chat(id=-1001, type="supergroup"),
            from_user=User(id=5, is_bot=False, first_name="Tester"),
            text=text,
        ).as_(bot)

    filt = GroupCommandFilter()
    assert _run(filt(msg("یه موضوع جدید بده"))) is True
    assert _run(filt(msg("پرسونا یه موضوع در مورد mbti بده"))) is True
    assert _run(filt(msg("این موضوع جالبه"))) is False
    assert _run(filt(msg("my persona top 5"))) is False


def test_handler_routes_topic_request_without_extra_confirmation(monkeypatch):
    import importlib
    from aiogram.types import Chat, Message, User

    router_mod = importlib.import_module("bot.group_commands.router")
    from bot.topic_scheduler import request_topic_on_demand as real_request

    _configure(monkeypatch)
    monkeypatch.setattr(settings, "group_commands_enabled", True)
    monkeypatch.setattr(settings, "group_commands_chat_ids", "-1001")
    monkeypatch.setattr(settings, "group_commands_user_cooldown_sec", 0)
    router_mod._handled_events.clear()

    seen = {}

    async def fake_request(intent, *, chat_id, requested_by_user_id, bot):
        seen["intent"] = intent
        seen["chat_id"] = chat_id
        seen["user_id"] = requested_by_user_id
        return {
            "success": True,
            "published": True,
            "pinned": True,
            "topic": {"id": 1, "title": "MBTI Topic", "status": "pinned"},
        }

    import bot.topic_scheduler as topic_scheduler

    monkeypatch.setattr(topic_scheduler, "request_topic_on_demand", fake_request)
    bot = _HandlerBot()
    message = Message(
        message_id=77,
        date=datetime.now(),
        chat=Chat(id=-1001, type="supergroup"),
        from_user=User(id=9, is_bot=False, first_name="Tester"),
        text="پرسونا یه موضوع در مورد mbti بده",
    ).as_(bot)

    _run(router_mod.handle_group_command(message))
    assert seen["intent"].kind == "subject"
    assert seen["intent"].requested_topic == "mbti"
    assert seen["chat_id"] == -1001 and seen["user_id"] == 9
    assert not bot.sent


def test_generate_topic_tool_registered():
    from database_tools.definitions import openai_tools

    names = {tool["function"]["name"] for tool in openai_tools()}
    assert "generate_topic" in names
    from database_tools.mcp_server import mcp

    tools = _run(mcp.list_tools())
    assert "generate_topic" in {tool.name for tool in tools}
