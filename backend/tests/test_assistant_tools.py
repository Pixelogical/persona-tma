from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select, text

from assistant_tools.common import parse_datetime, validate_chat_access
from assistant_tools.history import (
    archive_message,
    get_all_pinned_messages,
    get_member_context,
    get_message_context,
    handle_archive_update,
    mark_message_deleted,
    record_pinned_message,
    record_unpinned_message,
    search_chat_history,
)
from assistant_tools.reminders import (
    cancel_reminder,
    create_reminder,
    get_reminders,
    process_due_reminders,
)
from assistant_tools.sandbox import execute_python
from assistant_tools.summarize import summarize_conversation
from assistant_tools.telegram_actions import pin_group_message
from assistant_tools.web import fetch_webpage, web_search
from config import settings
from database_tools.definitions import execute_tool, execute_tool_async, openai_tools
from models import ChatMessage, PinnedMessage, Reminder, User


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


def _arch(db, mid, text_value, *, sender_id=101, username="pixelhs", name="Pixel •", ts=None, **kw):
    return archive_message(
        -1001,
        mid,
        sender_id=sender_id,
        sender_username=username,
        sender_display_name=name,
        text=text_value,
        timestamp=ts or datetime(2026, 1, 1, 10, 0, mid % 60),
        db=db,
        **kw,
    )


def test_archive_dedup_edit_delete(history_db):
    db = history_db
    r1 = _arch(db, 1, "hello world")
    r2 = _arch(db, 1, "hello world")
    assert r1["success"] and r2["success"]
    assert r2["action"] == "unchanged"
    assert db.scalar(select(func.count()).select_from(ChatMessage)) == 1

    edited = archive_message(
        -1001, 1, text="hello edited", is_edited=True, db=db
    )
    assert edited["success"] and edited["action"] == "updated"
    row = db.scalar(select(ChatMessage).where(ChatMessage.message_id == 1))
    assert row.text == "hello edited" and row.is_edited is True
    assert db.scalar(select(func.count()).select_from(ChatMessage)) == 1

    deleted = mark_message_deleted(-1001, 1, db=db)
    assert deleted["success"] and deleted["message"]["is_deleted"] is True


def test_persian_arabic_normalization_and_fts_search(history_db):
    db = history_db
    _arch(db, 1, "دربارهٔ قیمت بنزین و می‌رود صحبت کردیم")
    _arch(db, 2, "پاییز آمد", sender_id=102, username="sara", name="Sara")
    _arch(db, 3, "درباره‌ی بنزین پاسخ داد", sender_id=102, username="sara", name="Sara", reply_to_message_id=1)
    # Arabic yeh/kaf + no ZWNJ should still find folded Persian text.
    r = search_chat_history(chat_id=-1001, query="بنزين", db=db)
    assert r["success"] and r["count"] == 2
    r2 = search_chat_history(chat_id=-1001, query="ميرود", db=db)
    assert r2["success"] and r2["count"] == 1
    r3 = search_chat_history(chat_id=-1001, query="پاييز", db=db)
    assert r3["success"] and r3["count"] == 1

    by_sender = search_chat_history(chat_id=-1001, sender="Pixel", db=db)
    assert by_sender["success"] and by_sender["count"] == 1
    by_reply = search_chat_history(chat_id=-1001, reply_to_message_id=1, db=db)
    assert by_reply["success"] and by_reply["count"] == 1
    by_date = search_chat_history(
        chat_id=-1001,
        start_date="2026-01-01T09:00:00Z",
        end_date="2026-01-01T11:00:00Z",
        db=db,
    )
    assert by_date["success"] and by_date["count"] == 3
    by_type = search_chat_history(chat_id=-1001, message_type="text", db=db)
    assert by_type["success"] and by_type["count"] == 3


def test_message_context_and_reply_relationship(history_db):
    db = history_db
    for mid in range(1, 8):
        _arch(db, mid, f"message {mid}", ts=datetime(2026, 1, 1, 10, mid))
    ctx = get_message_context(-1001, 4, before=2, after=2, db=db)
    assert ctx["success"]
    assert [m["message_id"] for m in ctx["messages"]] == [2, 3, 4, 5, 6]
    assert ctx["message"]["message_id"] == 4
    missing = get_message_context(-1001, 999, db=db)
    assert missing["success"] is False


def test_pin_persistence_dedup_unpin_and_service_update(history_db):
    db = history_db
    _arch(db, 10, "pin this message", sender_id=101, username="pixelhs", name="Pixel")
    p1 = record_pinned_message(-1001, 10, pinned_by_id=5, pinned_by_name="Admin", db=db)
    p2 = record_pinned_message(-1001, 10, pinned_by_id=5, pinned_by_name="Admin", db=db)
    assert p1["success"] and p2["success"]
    assert db.scalar(select(func.count()).select_from(PinnedMessage)) == 1
    rec = p1["pinned_message"]
    assert rec["is_pinned"] is True and rec["text"] == "pin this message"
    rec2 = record_pinned_message(-1001, 10, pinned_by_id=5, db=db)["pinned_message"]
    assert rec2["status"] == "pinned"
    unp = record_unpinned_message(-1001, 10, db=db)
    assert unp["success"] and unp["pinned_message"]["is_pinned"] is False
    all_pins = get_all_pinned_messages(db=db)
    assert all_pins["success"] and all_pins["count"] == 1
    assert all_pins["pinned_messages"][0]["status"] == "unpinned"

    # Fake aiogram service update with pinned_message.
    pinned_msg = SimpleNamespace(
        message_id=20,
        chat=SimpleNamespace(id=-1001),
        from_user=SimpleNamespace(id=202, username="bob", first_name="Bob", last_name=None),
        text="important pinned",
        caption=None,
        date=datetime(2026, 1, 2, 10),
        content_type=None,
        reply_to_message=None,
        pinned_message=None,
    )
    service_msg = SimpleNamespace(
        message_id=21,
        chat=SimpleNamespace(id=-1001),
        from_user=SimpleNamespace(id=5, username="admin", first_name="Admin", last_name=None),
        text=None,
        caption=None,
        date=datetime(2026, 1, 2, 11),
        content_type=None,
        reply_to_message=None,
        pinned_message=pinned_msg,
    )
    res = handle_archive_update(SimpleNamespace(message=service_msg), db=db)
    assert res["success"]
    assert get_all_pinned_messages(db=db)["count"] == 2
    # Duplicate service event does not duplicate the pin row.
    handle_archive_update(SimpleNamespace(message=service_msg), db=db)
    assert get_all_pinned_messages(db=db)["count"] == 2


def test_member_context_never_fabricates_bio(history_db):
    db = history_db
    db.add(
        User(
            id=101, username="pixelhs", first_name="Pixel", last_name="A", points=3,
            mbti="XXXX", enneagram="XwX", socionics="XXX", bio=None,
        )
    )
    db.commit()
    _arch(db, 1, "بنزین گران شد", sender_id=101, username="pixelhs", name="Pixel A")
    _arch(db, 2, "بنزین و سفر", sender_id=101, username="pixelhs", name="Pixel A")
    _arch(db, 3, "سلام", sender_id=202, username="other", name="Other")
    r = get_member_context(-1001, user_id=101, db=db)
    assert r["success"]
    assert r["user_id"] == 101 and r["username"] == "pixelhs"
    assert r["telegram_profile"]["bio"] is None
    assert r["telegram_profile"]["bio_accessible"] is False
    assert len(r["recent_messages"]) == 2
    assert r["recent_activity"]["archived_message_count"] == 2
    by_name = get_member_context(-1001, username="pixelhs", db=db)
    assert by_name["success"] and by_name["user_id"] == 101
    assert get_member_context(-1001, user_id=999, db=db)["success"] is False


class _PinBot:
    def __init__(self, status="administrator", can_pin=True, fail=False):
        self.id = 999
        self.status = status
        self.can_pin = can_pin
        self.fail = fail
        self.pin_calls = []

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status=self.status, can_pin_messages=self.can_pin)

    async def pin_chat_message(self, **kwargs):
        self.pin_calls.append(kwargs)
        if self.fail:
            raise RuntimeError("pin rejected")


def test_pin_action_uses_disable_notification_and_checks_admin(history_db):
    db = history_db
    bot = _PinBot()
    ok = asyncio.run(pin_group_message(-1001, 55, bot=bot, db=db))
    assert ok["success"]
    assert bot.pin_calls == [{"chat_id": -1001, "message_id": 55, "disable_notification": True}]

    not_admin = asyncio.run(
        pin_group_message(-1001, 55, bot=_PinBot(status="member"), db=db)
    )
    assert not_admin["success"] is False and "administrator" in not_admin["error"]

    no_perm = asyncio.run(
        pin_group_message(-1001, 55, bot=_PinBot(can_pin=False), db=db)
    )
    assert no_perm["success"] is False

    rejected = asyncio.run(
        pin_group_message(-1001, 55, bot=_PinBot(fail=True), db=db)
    )
    assert rejected["success"] is False and "rejected" in rejected["error"]


def test_reminder_persistence_delivery_dedup_failure_and_cancel(db):
    now = datetime(2026, 6, 1, 12, 0, 0)
    r = create_reminder(
        -1001, "drink water", (now - timedelta(seconds=1)).isoformat() + "Z",
        user_id=101, timezone_name="UTC", db=db,
    )
    assert r["success"] and r["reminder"]["status"] == "pending"
    rid = r["reminder_id"]
    listed = get_reminders(chat_id=-1001, db=db)
    assert listed["success"] and listed["count"] == 1

    class Bot:
        def __init__(self, fail=False):
            self.sent = []
            self.fail = fail
        async def send_message(self, chat_id, text, **kwargs):
            if self.fail:
                raise RuntimeError("network down")
            self.sent.append((chat_id, text))

    bot = Bot()
    result = asyncio.run(process_due_reminders(now=now, bot=bot, db=db))
    assert result["success"] and result["delivered"] == 1 and result["failed"] == 0
    assert bot.sent == [(-1001, "⏰ Reminder: drink water")]
    # Second scheduler tick cannot duplicate delivery.
    again = asyncio.run(process_due_reminders(now=now, bot=bot, db=db))
    assert again["delivered"] == 0 and len(bot.sent) == 1

    # Failed delivery records error, prevents retry loop.
    r2 = create_reminder(-1001, "fail me", (now - timedelta(seconds=1)).isoformat() + "Z", timezone_name="UTC", db=db)
    bad_bot = Bot(fail=True)
    failed = asyncio.run(process_due_reminders(now=now, bot=bad_bot, db=db))
    assert failed["failed"] == 1
    row = db.get(Reminder, r2["reminder_id"])
    assert row.status == "failed" and "network down" in row.last_error

    r3 = create_reminder(-1001, "cancel me", (now + timedelta(hours=1)).isoformat() + "Z", timezone_name="UTC", db=db)
    c = cancel_reminder(r3["reminder_id"], chat_id=-1001, db=db)
    assert c["success"] and c["reminder"]["status"] == "cancelled"
    assert cancel_reminder(999999, db=db)["success"] is False

    # Invalid timezone/date validation.
    assert create_reminder(-1001, "x", "2030-01-01T10:00:00", timezone_name="Mars/Phobos", db=db)["success"] is False
    assert create_reminder(-1001, "x", "not-a-date", timezone_name="UTC", db=db)["success"] is False


def test_summarize_conversation_chunks_and_citations(history_db, monkeypatch):
    db = history_db
    for i in range(1, 6):
        _arch(db, i, f"discussion message {i}", ts=datetime(2026, 1, 1, 10, i))
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "summarize_chunk_size", 2)
    calls = []

    def handler(request):
        calls.append(request)
        body = json.loads(request.content)
        content = json.dumps(
            {
                "summary": "summary text [message_id=1]",
                "decisions": ["decided X [message_id=2]"],
                "unanswered_questions": ["what about Y? [message_id=3]"],
                "action_items": ["do Z [message_id=4]"],
            }
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await summarize_conversation(-1001, db=db, client=client)

    result = asyncio.run(run())
    assert result["success"]
    assert result["chunk_count"] == 3 and len(calls) == 3
    assert "summary text" in result["summary"]
    assert result["decisions"] and result["unanswered_questions"] and result["action_items"]
    assert result["referenced_message_ids"] == [1, 2, 3, 4, 5]

    empty = asyncio.run(
        summarize_conversation(-1001, topic="no-such-topic-zzz", db=db)
    )
    assert empty["success"] and empty["message_count"] == 0


def test_web_error_handling_and_results(history_db, monkeypatch):
    monkeypatch.setattr(settings, "duckduckgo_mcp_command", "/definitely/missing/ddg-mcp")
    missing = asyncio.run(web_search("test"))
    assert missing["success"] is False and "DuckDuckGo MCP" in missing["error"]
    bad_url = asyncio.run(fetch_webpage("ftp://bad"))
    assert bad_url["success"] is False
    private_url = asyncio.run(fetch_webpage("http://127.0.0.1/admin"))
    assert private_url["success"] is False and "private" in private_url["error"].lower()

    # Real duckduckgo-mcp-server tool name/schema is used and parsed.
    async def fake_ddg(tool_name, arguments, timeout=None):
        assert tool_name == "search"
        assert arguments == {"query": "query", "max_results": 3}
        return {
            "result": (
                "Found 1 search results:\n\n"
                "1. Example title\n"
                "   URL: https://example.com/a\n"
                "   Summary: Useful snippet\n"
            )
        }

    monkeypatch.setattr("assistant_tools.web._call_duckduckgo", fake_ddg)
    ok = asyncio.run(web_search("query", 3))
    assert ok["success"] and ok["provider"] == "duckduckgo_mcp"
    assert ok["results"][0]["title"] == "Example title"
    assert ok["results"][0]["url"] == "https://example.com/a"
    assert ok["results"][0]["snippet"] == "Useful snippet"

    # Empty and rate-limited responses are structured, not crashes.
    async def empty_ddg(tool_name, arguments, timeout=None):
        return {"result": "No results were found for your search query. Try rephrasing."}

    monkeypatch.setattr("assistant_tools.web._call_duckduckgo", empty_ddg)
    empty = asyncio.run(web_search("nothing"))
    assert empty["success"] and empty["count"] == 0 and empty["results"] == []

    async def blocked_ddg(tool_name, arguments, timeout=None):
        return {
            "result": (
                "DuckDuckGo blocked or challenged the search request (HTTP 202) "
                "using the httpx backend."
            )
        }

    monkeypatch.setattr("assistant_tools.web._call_duckduckgo", blocked_ddg)
    limited = asyncio.run(web_search("rate limited"))
    assert limited["success"] is False and limited.get("retryable") is True

    # fetch_webpage maps to the real fetch_content tool/schema and preserves url/title.
    async def fake_fetch(tool_name, arguments, timeout=None):
        assert tool_name == "fetch_content"
        assert arguments["url"] == "https://example.com/page"
        assert arguments["parse_mode"] == "main"
        return {
            "result": (
                "Readable main content.\n\n---\n"
                "[Content info: Showing characters 0-23 of 100 total. "
                "Use start_index=23 to see more | parse=main]"
            )
        }

    async def fake_title(url, client=None):
        return "Example Page"

    monkeypatch.setattr("assistant_tools.web._call_duckduckgo", fake_fetch)
    monkeypatch.setattr("assistant_tools.web._fetch_page_title", fake_title)
    page = asyncio.run(fetch_webpage("https://example.com/page", max_chars=500))
    assert page["success"] and page["title"] == "Example Page"
    assert page["url"] == "https://example.com/page"
    assert page["content"] == "Readable main content."
    assert page["truncated"] is True

    async def fetch_error(tool_name, arguments, timeout=None):
        return {"result": "Error: The request timed out while trying to fetch the webpage."}

    monkeypatch.setattr("assistant_tools.web._call_duckduckgo", fetch_error)
    failed = asyncio.run(fetch_webpage("https://example.com/slow"))
    assert failed["success"] is False

    # Protocol-level isError results raise instead of becoming {"text": ...}.
    with pytest.raises(Exception, match="MCP tool failed"):
        from assistant_tools.mcp_client import _content_to_payload

        _content_to_payload(
            {
                "content": [{"type": "text", "text": "MCP tool failed"}],
                "isError": True,
            }
        )


def test_execute_python_limits_and_mocked_sandbox(monkeypatch):
    monkeypatch.setattr(settings, "e2b_api_key", "")
    missing = asyncio.run(execute_python("print(1)"))
    assert missing["success"] is False and "E2B_API_KEY" in missing["error"]

    monkeypatch.setattr(settings, "e2b_api_key", "test-key")
    too_long = asyncio.run(execute_python("print(1)", timeout=999))
    assert too_long["success"] is False and "timeout" in too_long["error"]

    seen = {}

    class _Logs:
        stdout = ["hello\n"]
        stderr = ["warn\n"]

    class _Exec:
        logs = _Logs()
        error = None
        results = []

    class _FakeSandbox:
        def run_code(self, code, timeout=None):
            seen["code"] = code
            seen["timeout"] = timeout
            return _Exec()

        def kill(self):
            seen["killed"] = True

    result = asyncio.run(
        execute_python(
            "print('hello')",
            timeout=5,
            sandbox_factory=lambda api_key, timeout: _FakeSandbox(),
        )
    )
    assert result["success"] and result["status"] == "ok"
    assert result["stdout"] == "hello\n" and result["stderr"] == "warn\n"
    assert seen == {"code": "print('hello')", "timeout": 5, "killed": True}


def test_unauthorized_chat_and_invalid_arguments(db, monkeypatch):
    monkeypatch.setattr(settings, "assistant_allowed_chat_ids", "-1001")
    assert validate_chat_access(-1001) == -1001
    denied = search_chat_history(chat_id=-9999, db=db)
    assert denied["success"] is False and "authorized" in denied["error"].lower()
    assert create_reminder(-9999, "x", "2030-01-01T10:00:00Z", db=db)["success"] is False

    bad_args = execute_tool("search_chat_history", {"sql": "DROP TABLE songs"})
    assert bad_args["success"] is False and "supported_arguments" in bad_args
    bad_json = execute_tool("search_chat_history", "not-json")
    assert bad_json["success"] is False
