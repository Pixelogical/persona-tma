from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from aiogram.types import Chat, Message, User
from sqlalchemy import select

from assistant_tools import topic_editing
from assistant_tools.topic_editing import (
    TopicEditAmbiguousError,
    TopicEditPlan,
    TopicEditValidationError,
    apply_edit_changes,
    build_edit_blocks,
    plan_topic_edit,
)
from assistant_tools.topics import create_topic_record
from bot import topic_editor
from bot.group_commands import topic_edit_router
from bot.group_commands.topic_edit_intent import detect_topic_edit_intent
from bot.group_commands.topic_edit_router import TopicEditFilter, handle_topic_edit
from bot.topic_editor import (
    edit_topic,
    recover_pending_topic_edits,
    user_can_edit_topic,
)
from config import settings
from models import ChatMessage, Topic, TopicRevision

CHAT_ID = -1003784999585


class _EditBot:
    def __init__(self, *, fail: str | None = None, status: str = "administrator"):
        self.calls = []
        self.fail = fail
        self.status = status

    async def edit_message_text(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError(self.fail)
        return {"message_id": kwargs["message_id"]}

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.status)


def _published_topic(db, *, requester=555, title="Old title", content="1. One?\n2. Two?\n3. Three?"):
    topic = create_topic_record(
        CHAT_ID,
        status="pinned",
        title=title,
        content=content,
        telegram_message_id=9001,
        requested_by_user_id=requester,
        db=db,
    )
    db.add(
        ChatMessage(
            chat_id=CHAT_ID,
            message_id=9001,
            sender_id=999,
            text="old archived text",
            normalized_text="old archived text",
            message_type="text",
            timestamp=datetime.utcnow(),
        )
    )
    db.commit()
    return topic


@pytest.mark.parametrize(
    "text, expected",
    [
        ("change the second question", True),
        ("Persona, edit the title", True),
        ("please remove question 3", True),
        ("make the second question shorter", True),
        ("سوال دوم رو عوض کن", True),
        ("سوال دومو حذف کن", True),
        ("تغییرش بده", True),
        ("سوال دوم رو کوتاه‌تر کن", True),
        ("این سوال خیلی قشنگ بود", False),
        ("don't change it", False),
        ("عوضش نکن", False),
        ("/edit something", False),
        ("what do you think about the second question?", False),
    ],
)
def test_edit_intent_is_explicit_and_bilingual(text, expected):
    intent = detect_topic_edit_intent(text)
    assert (intent is not None) is expected
    if expected and ("سوال" in text or "تغییر" in text):
        assert intent.language == "fa"


def test_blocks_and_targeted_replace_leave_other_questions_untouched():
    content = "1. First question?\n2. Second question?\n3. Third question?"
    blocks = build_edit_blocks(content)
    assert [block.text for block in blocks] == [
        "1. First question?",
        "2. Second question?",
        "3. Third question?",
    ]
    title, new_content = apply_edit_changes(
        "Title",
        content,
        [
            {
                "scope": "content",
                "action": "replace_block",
                "block_id": "b2",
                "new_text": "2. A completely different second question?",
            }
        ],
    )
    assert title == "Title"
    assert new_content == (
        "1. First question?\n"
        "2. A completely different second question?\n"
        "3. Third question?"
    )


def test_delete_question_renumbers_following_questions():
    content = "1. First question?\n2. Second question?\n3. Third question?"
    _, new_content = apply_edit_changes(
        "Title",
        content,
        [{"scope": "content", "action": "delete_block", "block_id": "b2"}],
    )
    assert new_content == "1. First question?\n2. Third question?"


def test_renumber_lists_across_blank_lines_and_persian_digits():
    content = (
        "یه دست گرمی.\n\n"
        "۱. سوال اول\n\n"
        "۱. سوال دوم\n\n"
        "۱. سوال سوم"
    )
    _, new_content = apply_edit_changes(
        "Title",
        content,
        [
            {
                "scope": "content",
                "action": "replace_block",
                "block_id": "b3",
                "new_text": "۱. سوال دوم اصلاح‌شده",
            }
        ],
    )
    assert new_content == (
        "یه دست گرمی.\n\n"
        "۱. سوال اول\n\n"
        "۲. سوال دوم اصلاح‌شده\n\n"
        "۳. سوال سوم"
    )


def test_replace_span_and_title_full_replacement():
    title, content = apply_edit_changes(
        "Old title",
        "A scenario. What would you do?",
        [
            {"scope": "title", "action": "replace_all", "new_text": "New title"},
            {
                "scope": "content",
                "action": "replace_span",
                "old_text": "What would you do?",
                "new_text": "Why would you do it?",
            },
        ],
    )
    assert title == "New title"
    assert content == "A scenario. Why would you do it?"


def test_whole_content_replacement_and_html_is_not_accepted_as_formatting():
    title, content = apply_edit_changes(
        "Title",
        "Old body",
        [{"scope": "content", "action": "replace_all", "new_text": "A new <topic> & body"}],
    )
    assert title == "Title"
    assert content == "A new <topic> & body"


def test_repeated_span_is_rejected_as_ambiguous():
    with pytest.raises(TopicEditAmbiguousError):
        apply_edit_changes(
            "Title",
            "First thing. Second thing.",
            [{"scope": "content", "action": "delete_span", "old_text": "thing"}],
        )


def test_empty_topic_and_overlapping_edits_are_rejected():
    with pytest.raises(TopicEditValidationError):
        apply_edit_changes(
            "Title",
            "Body",
            [{"scope": "content", "action": "replace_all", "new_text": "   "}],
        )
    with pytest.raises(TopicEditValidationError):
        apply_edit_changes(
            "Title",
            "Body text",
            [
                {
                    "scope": "content",
                    "action": "replace_span",
                    "old_text": "Body",
                    "new_text": "Other",
                },
                {
                    "scope": "content",
                    "action": "delete_span",
                    "old_text": "Body",
                },
            ],
        )


def test_requester_admin_and_allow_all_permissions(db, monkeypatch):
    topic = _published_topic(db, requester=555)
    bot = _EditBot(status="administrator")
    assert asyncio.run(
        user_can_edit_topic(topic, user_id=555, chat_id=CHAT_ID, bot=bot)
    ) is True
    assert asyncio.run(
        user_can_edit_topic(topic, user_id=777, chat_id=CHAT_ID, bot=bot)
    ) is True
    bot.status = "member"
    assert asyncio.run(
        user_can_edit_topic(topic, user_id=777, chat_id=CHAT_ID, bot=bot)
    ) is False
    monkeypatch.setattr(settings, "topic_editing_allow_all_members", True)
    assert asyncio.run(
        user_can_edit_topic(topic, user_id=777, chat_id=CHAT_ID, bot=bot)
    ) is True


def test_edit_topic_updates_same_message_db_revision_and_archive(db, monkeypatch):
    topic = _published_topic(db)
    bot = _EditBot()
    title = "Edited title"
    content = "1. One?\n2. Edited second?\n3. Three?"

    async def fake_plan(*args, **kwargs):
        return TopicEditPlan(
            status="edit", title=title, content=content
        )

    monkeypatch.setattr(topic_editor, "plan_topic_edit", fake_plan)
    result = asyncio.run(
        edit_topic(
            topic_id=topic["id"],
            instruction="change the second question",
            language="en",
            editor_user_id=555,
            editor_username="editor",
            bot=bot,
            db=db,
        )
    )
    assert result["status"] == "applied"
    assert len(bot.calls) == 1
    call = bot.calls[0]
    assert call["chat_id"] == CHAT_ID
    assert call["message_id"] == 9001
    assert "Edited second?" in call["text"]
    assert "&lt;" not in call["text"]
    assert call["link_preview_options"].is_disabled is True

    db.expire_all()
    row = db.get(Topic, topic["id"])
    assert row.title == title and row.content == content
    assert row.edit_version == 1
    revisions = list(db.scalars(select(TopicRevision)).all())
    assert len(revisions) == 1
    assert revisions[0].status == "applied"
    assert revisions[0].instruction == "change the second question"
    assert revisions[0].editor_user_id == 555
    archived = db.scalar(select(ChatMessage).where(ChatMessage.message_id == 9001))
    assert "Edited second?" in archived.text
    assert archived.is_edited is True


def test_clarification_does_not_call_telegram_or_write_revision(db, monkeypatch):
    topic = _published_topic(db)
    bot = _EditBot()

    async def fake_plan(*args, **kwargs):
        return TopicEditPlan(
            status="clarify", clarification="Which one?"
        )

    monkeypatch.setattr(topic_editor, "plan_topic_edit", fake_plan)
    result = asyncio.run(
        edit_topic(
            topic_id=topic["id"],
            instruction="change it",
            language="en",
            editor_user_id=555,
            editor_username=None,
            bot=bot,
            db=db,
        )
    )
    assert result["status"] == "clarify"
    assert result["clarification"] == "Which one?"
    assert bot.calls == []
    assert db.scalars(select(TopicRevision)).all() == []


def test_telegram_failure_leaves_topic_content_unchanged(db, monkeypatch):
    topic = _published_topic(db)
    bot = _EditBot(fail="Bad Request: message to edit not found")

    async def fake_plan(*args, **kwargs):
        return TopicEditPlan(
            status="edit", title="New", content="New content"
        )

    monkeypatch.setattr(topic_editor, "plan_topic_edit", fake_plan)
    result = asyncio.run(
        edit_topic(
            topic_id=topic["id"],
            instruction="rewrite it",
            language="en",
            editor_user_id=555,
            editor_username=None,
            bot=bot,
            db=db,
        )
    )
    assert result["status"] == "telegram_error"
    db.expire_all()
    row = db.get(Topic, topic["id"])
    assert row.title == "Old title" and row.edit_version == 0
    revision = db.scalar(select(TopicRevision))
    assert revision.status == "failed"

    # A failed attempt releases the next version so a retry can reserve it.
    bot.fail = None
    retry = asyncio.run(
        edit_topic(
            topic_id=topic["id"],
            instruction="rewrite it",
            language="en",
            editor_user_id=555,
            editor_username=None,
            bot=bot,
            db=db,
        )
    )
    assert retry["status"] == "applied"
    db.expire_all()
    assert db.get(Topic, topic["id"]).edit_version == 1


def test_not_modified_is_idempotent_success(db, monkeypatch):
    topic = _published_topic(db)
    bot = _EditBot(fail="Bad Request: message is not modified")

    async def fake_plan(*args, **kwargs):
        return TopicEditPlan(
            status="edit", title="New", content="New content"
        )

    monkeypatch.setattr(topic_editor, "plan_topic_edit", fake_plan)
    result = asyncio.run(
        edit_topic(
            topic_id=topic["id"],
            instruction="rewrite it",
            language="en",
            editor_user_id=555,
            editor_username=None,
            bot=bot,
            db=db,
        )
    )
    assert result["status"] == "applied"
    assert result["not_modified"] is True


def test_stale_plan_conflicts_instead_of_overwriting(db, monkeypatch):
    topic = _published_topic(db)

    async def fake_plan(*args, **kwargs):
        row = db.get(Topic, topic["id"])
        row.title = "Changed elsewhere"
        row.edit_version = 1
        db.commit()
        return TopicEditPlan(
            status="edit", title="Stale new", content="Stale content"
        )

    monkeypatch.setattr(topic_editor, "plan_topic_edit", fake_plan)
    bot = _EditBot()
    result = asyncio.run(
        edit_topic(
            topic_id=topic["id"],
            instruction="rewrite it",
            language="en",
            editor_user_id=555,
            editor_username=None,
            bot=bot,
            db=db,
        )
    )
    assert result["status"] == "changed"
    assert bot.calls == []
    db.expire_all()
    assert db.get(Topic, topic["id"]).title == "Changed elsewhere"


def test_pending_revision_recovery_retries_edit_and_commits(db, monkeypatch):
    topic = _published_topic(db)
    db.add(
        TopicRevision(
            topic_id=topic["id"],
            edit_version=1,
            editor_user_id=555,
            instruction="change it",
            old_title="Old title",
            old_content="1. One?\n2. Two?\n3. Three?",
            new_title="Recovered title",
            new_content="Recovered body",
            status="pending",
        )
    )
    db.commit()
    bot = _EditBot()
    # recover_pending_topic_edits uses its own session; point SessionLocal at
    # this test's in-memory connection through the module-level factory.
    monkeypatch.setattr(topic_editor, "SessionLocal", lambda: db)
    asyncio.run(recover_pending_topic_edits(bot=bot))
    assert len(bot.calls) == 1
    db.expire_all()
    row = db.get(Topic, topic["id"])
    assert row.title == "Recovered title"
    assert row.content == "Recovered body"
    assert row.edit_version == 1
    revision = db.scalar(select(TopicRevision))
    assert revision.status == "applied"


def test_planner_applies_structured_patch(monkeypatch):
    async def fake_llm(system_prompt, payload, client=None):
        assert payload["content_blocks"][1]["id"] == "b2"
        return json.dumps(
            {
                "clarification": None,
                "changes": [
                    {
                        "scope": "content",
                        "action": "replace_block",
                        "block_id": "b2",
                        "new_text": "2. A new second question?",
                    }
                ],
            }
        )

    monkeypatch.setattr(topic_editing, "_call_planner_llm", fake_llm)
    result = asyncio.run(
        plan_topic_edit(
            "change the second question",
            title="Title",
            content="1. First?\n2. Second?\n3. Third?",
            language="en",
        )
    )
    assert result.status == "edit"
    assert result.title == "Title"
    assert result.content == "1. First?\n2. A new second question?\n3. Third?"


def test_planner_retries_invalid_patch_then_succeeds(monkeypatch):
    calls = []

    async def fake_llm(system_prompt, payload, client=None):
        calls.append(payload)
        if len(calls) == 1:
            return json.dumps(
                {
                    "clarification": None,
                    "changes": [
                        {
                            "scope": "content",
                            "action": "replace_span",
                            "old_text": "not in the topic",
                            "new_text": "replacement",
                        }
                    ],
                }
            )
        return json.dumps(
            {
                "clarification": None,
                "changes": [
                    {
                        "scope": "title",
                        "action": "replace_all",
                        "new_text": "Corrected title",
                    }
                ],
            }
        )

    monkeypatch.setattr(topic_editing, "_call_planner_llm", fake_llm)
    result = asyncio.run(
        plan_topic_edit(
            "change the title",
            title="Old",
            content="Body",
            language="en",
        )
    )
    assert result.status == "edit"
    assert result.title == "Corrected title"
    assert len(calls) == 2
    assert "validation_feedback" in calls[1]


def test_planner_returns_clarification_and_handles_ambiguity(monkeypatch):
    async def clarifying_llm(system_prompt, payload, client=None):
        return json.dumps(
            {"clarification": "Which question do you mean?", "changes": []}
        )

    monkeypatch.setattr(topic_editing, "_call_planner_llm", clarifying_llm)
    result = asyncio.run(
        plan_topic_edit(
            "change the second one",
            title="Title",
            content="1. First?\n2. Second?\n3. Third?",
            language="en",
        )
    )
    assert result.status == "clarify"
    assert result.clarification == "Which question do you mean?"

    async def ambiguous_llm(system_prompt, payload, client=None):
        return json.dumps(
            {
                "clarification": None,
                "changes": [
                    {
                        "scope": "content",
                        "action": "delete_span",
                        "old_text": "question",
                    }
                ],
            }
        )

    monkeypatch.setattr(topic_editing, "_call_planner_llm", ambiguous_llm)
    result = asyncio.run(
        plan_topic_edit(
            "remove the repeated word",
            title="Title",
            content="question one question two",
            language="en",
        )
    )
    assert result.status == "clarify"
    assert "which exact" in result.clarification.lower()


class _RouterBot:
    def __init__(self):
        self.sent = []
        self.reactions = []
        self.actions = []

    async def __call__(self, method, **kwargs):
        reaction = getattr(method, "reaction", None)
        if reaction is not None:
            self.reactions.append(reaction)
        else:
            self.sent.append(method)
        return None

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, action))


def _router_message(text, bot, *, message_id=77, user_id=987654):
    target = Message(
        message_id=9001,
        date=datetime.now(),
        chat=Chat(id=CHAT_ID, type="supergroup"),
        from_user=User(id=999, is_bot=True, first_name="Persona"),
        text="Topic",
    )
    return Message(
        message_id=message_id,
        date=datetime.now(),
        chat=Chat(id=CHAT_ID, type="supergroup"),
        from_user=User(id=user_id, is_bot=False, first_name="Tester"),
        text=text,
        reply_to_message=target,
    ).as_(bot)


def _configure_router(monkeypatch):
    monkeypatch.setattr(settings, "group_commands_enabled", True)
    monkeypatch.setattr(settings, "group_commands_chat_ids", str(CHAT_ID))
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "group_commands_user_cooldown_sec", 0)
    monkeypatch.setattr(settings, "topic_editing_enabled", True)


def test_filter_accepts_explicit_edit_reply_to_topic_only(monkeypatch):
    _configure_router(monkeypatch)
    topic = {"id": 1, "requested_by_user_id": 555}
    monkeypatch.setattr(topic_edit_router, "get_topic_by_message", lambda *a, **k: topic)
    bot = _RouterBot()
    flt = TopicEditFilter()

    edit_message = _router_message("change the second question", bot)
    assert asyncio.run(flt(edit_message)) is True
    comment_message = _router_message("the second question is interesting", bot)
    assert asyncio.run(flt(comment_message)) is False

    monkeypatch.setattr(topic_edit_router, "get_topic_by_message", lambda *a, **k: None)
    assert asyncio.run(flt(edit_message)) is False


def test_router_replies_success_and_passes_instruction(monkeypatch):
    _configure_router(monkeypatch)
    topic = {"id": 42, "requested_by_user_id": 987654}
    monkeypatch.setattr(topic_edit_router, "get_topic_by_message", lambda *a, **k: topic)
    monkeypatch.setattr(topic_edit_router, "detect_topic_edit_intent", lambda text: SimpleNamespace(instruction="change the second question", language="en"))
    monkeypatch.setattr(topic_edit_router, "is_allowed_command_chat", lambda chat_id: True)

    async def allowed(*args, **kwargs):
        return True

    async def fake_edit(**kwargs):
        assert kwargs["topic_id"] == 42
        assert kwargs["instruction"] == "change the second question"
        return {"status": "applied", "success": True}

    monkeypatch.setattr(topic_edit_router, "user_can_edit_topic", allowed)
    monkeypatch.setattr(topic_edit_router, "edit_topic", fake_edit)
    bot = _RouterBot()
    message = _router_message("change the second question", bot)
    asyncio.run(handle_topic_edit(message, event_update=SimpleNamespace(update_id=12345)))
    assert bot.sent == []
    assert len(bot.reactions) == 1
    assert bot.reactions[0][0].emoji == "👍"
