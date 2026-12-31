from __future__ import annotations

import asyncio
import json

import httpx

from config import settings
from bot.group_commands.interpreter import run_command


def _set_llm_settings(monkeypatch):
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "test-key")
    monkeypatch.setattr(settings, "group_commands_llm_base_url", "https://example.test/v1")
    monkeypatch.setattr(settings, "group_commands_llm_model", "test-model")
    monkeypatch.setattr(settings, "group_commands_llm_timeout", 5.0)


def _response(message: dict) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": message}]})


def test_agent_calls_filter_tool_then_answers(monkeypatch, tmp_path):
    _set_llm_settings(monkeypatch)
    db_path = tmp_path / "agent.sqlite"
    db_path.touch()
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_path}")
    calls = []
    replies = iter(
        [
            _response(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "filter_database",
                                "arguments": json.dumps(
                                    {
                                        "table": "nonexistent_table",
                                        "filters": [
                                            {"field": "title", "op": "=", "value": "x"}
                                        ],
                                    }
                                ),
                            },
                        }
                    ],
                }
            ),
            _response({"role": "assistant", "content": "No matching data was found."}),
        ]
    )

    def handler(request: httpx.Request):
        calls.append(request)
        return next(replies)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await run_command("search x", client=client)

    answer = asyncio.run(run())
    assert answer == "No matching data was found."
    assert len(calls) == 2
    first_body = json.loads(calls[0].content)
    tool_names = {t["function"]["name"] for t in first_body["tools"]}
    assert {"get_database_schema", "filter_database", "search_chat_history"} <= tool_names
    second_body = json.loads(calls[1].content)
    tool_message = second_body["messages"][-1]
    assert tool_message["role"] == "tool"
    result = json.loads(tool_message["content"])
    assert result["success"] is False
    assert "Unknown table" in result["error"]


def test_agent_requires_api_key(monkeypatch):
    _set_llm_settings(monkeypatch)
    monkeypatch.setattr(settings, "group_commands_llm_api_key", "")
    import pytest
    from bot.group_commands.interpreter import InterpreterError

    with pytest.raises(InterpreterError):
        asyncio.run(run_command("top songs"))
