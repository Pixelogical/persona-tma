from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from config import settings
from bot.group_commands import interpreter as interpreter_module
from bot.group_commands.interpreter import InterpreterError, interpret_command
from bot.group_commands.intents import CommandIntent


def _set_llm_settings(monkeypatch):
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "group_commands_llm_timeout", 5.0)


def _completion(content: str, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        json={"choices": [{"message": {"content": content}}]},
    )


def _run_with_handler(handler, text="top 5 songs", has_replied_song=False):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            return await interpret_command(
                text,
                has_replied_song=has_replied_song,
                client=client,
            )

    return asyncio.run(run())


def test_interpret_returns_validated_intent_and_sends_command_as_data(monkeypatch):
    _set_llm_settings(monkeypatch)
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        return _completion(
            json.dumps(
                {
                    "intent": "chart",
                    "tab": "top",
                    "limit": 5,
                    "confidence": 0.95,
                    "ignored_extra": "ok",
                }
            )
        )

    intent = _run_with_handler(handler, text="top 5 songs", has_replied_song=True)

    assert intent.intent == "chart"
    assert intent.tab == "top" and intent.limit == 5
    assert intent.confidence == 0.95
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == "https://example.test/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer test-key"

    body = json.loads(request.content)
    assert body["model"] == "test-model"
    assert body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0]["role"] == "system"
    payload = json.loads(body["messages"][1]["content"])
    assert payload == {"command": "top 5 songs", "reply_to_song": True}
    assert "test-key" not in request.content.decode("utf-8")


def test_interpreter_retries_once_after_invalid_json(monkeypatch):
    _set_llm_settings(monkeypatch)
    replies = iter(
        [
            "not valid json",
            json.dumps({"intent": "search", "query": "داریوش", "confidence": 0.9}),
        ]
    )
    requests = []

    def handler(request: httpx.Request):
        requests.append(request)
        return _completion(next(replies))

    intent = _run_with_handler(handler, text="آهنگ‌های داریوش")

    assert intent.intent == "search" and intent.query == "داریوش"
    assert len(requests) == 2
    second_body = json.loads(requests[1].content)
    assert len(second_body["messages"]) == 4
    assert second_body["messages"][2]["role"] == "assistant"
    assert "invalid" in second_body["messages"][3]["content"]


def test_interpreter_rejects_invalid_schema_twice(monkeypatch):
    _set_llm_settings(monkeypatch)
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        return _completion(json.dumps({"intent": "rate_song", "stars": 5}))

    with pytest.raises(InterpreterError):
        _run_with_handler(handler, text="rate this")
    assert len(calls) == 2


def test_interpreter_retries_transient_http_failure(monkeypatch):
    _set_llm_settings(monkeypatch)
    monkeypatch.setattr(interpreter_module.asyncio, "sleep", lambda *_: _noop())
    replies = iter(
        [
            httpx.Response(500, text="upstream error"),
            _completion(json.dumps({"intent": "help", "confidence": 0.9})),
        ]
    )
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        return next(replies)

    intent = _run_with_handler(handler, text="what can you do?")

    assert intent.intent == "help"
    assert len(calls) == 2


async def _noop():
    return None


def test_interpreter_does_not_retry_auth_errors(monkeypatch):
    _set_llm_settings(monkeypatch)
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        return httpx.Response(401, text="unauthorized")

    with pytest.raises(InterpreterError):
        _run_with_handler(handler, text="top songs")
    assert len(calls) == 1


def test_interpreter_timeout_is_not_retried(monkeypatch):
    _set_llm_settings(monkeypatch)
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(InterpreterError):
        _run_with_handler(handler, text="top songs")
    assert len(calls) == 1


def test_interpreter_requires_api_key(monkeypatch):
    _set_llm_settings(monkeypatch)
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "")

    with pytest.raises(InterpreterError):
        asyncio.run(interpret_command("top songs"))


def test_intent_schema_is_closed_and_read_only():
    assert CommandIntent(intent="chart").tab == "trending"
    assert CommandIntent(intent="song_info", query="x").target == "query"
    assert CommandIntent(intent="song_info", target="reply").target == "reply"
    assert CommandIntent(intent="playlists").limit is None
    assert CommandIntent(intent="playlists").mine is False

    with pytest.raises(ValidationError):
        CommandIntent(intent="search")  # query required
    with pytest.raises(ValidationError):
        CommandIntent(intent="song_info")  # reply target or query required
    with pytest.raises(ValidationError):
        CommandIntent(intent="playlist_info")  # query required
    with pytest.raises(ValidationError):
        CommandIntent(intent="chart", limit=11)
    with pytest.raises(ValidationError):
        CommandIntent(intent="chart", confidence=1.5)
    with pytest.raises(ValidationError):
        CommandIntent(intent="rate_song")  # no mutation intent exists
    with pytest.raises(ValidationError):
        CommandIntent(intent="chart", tab="random")