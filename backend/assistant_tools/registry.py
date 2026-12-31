"""OpenAI/MCP tool definitions and dispatch for all general assistant tools."""
from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any, Dict, List, Optional

from assistant_tools.common import error_result
from assistant_tools.history import (
    get_all_pinned_messages,
    get_discussion_context,
    get_member_context,
    get_message_context,
    search_chat_history,
)
from assistant_tools.ranking import (
    rank_members_by_song_taste,
    rank_most_active_members,
    rank_songs_weighted,
)
from assistant_tools.reminders import (
    cancel_reminder,
    create_reminder,
    get_reminders,
)
from assistant_tools.telegram_actions import pin_group_message
from assistant_tools.summarize import summarize_conversation
from assistant_tools.web import fetch_webpage, web_search
from assistant_tools.sandbox import execute_python

# ---------------------------------------------------------------------------
# Tool descriptions: short, explicit, and written for weaker tool-calling LLMs.
# ---------------------------------------------------------------------------

TOOL_DESCRIPTIONS: Dict[str, str] = {
    "search_chat_history": (
        "Search Telegram group messages that Persona archived in its own database. "
        "Use for questions like 'what did we say about X', 'find Pixel's message about بنزین', "
        "or messages on a date/reply. Telegram Bot API cannot fetch arbitrary remote history; "
        "only Persona-archived messages are searched. Returns message ids, senders, timestamps, "
        "text and reply ids. Example: sender='Pixel', query='بنزین'."
    ),
    "get_message_context": (
        "Get one archived message and surrounding discussion in chronological order. "
        "Use message ids from search results. Parameters: chat_id, message_id, before=5, after=5. "
        "Returns the target message, before_messages, after_messages and full messages list."
    ),
    "get_discussion_context": (
        "Retrieve the archived discussion relevant to a triggering message, for opinion or "
        "context questions. Starts at message_id, follows reply_to_message_id parent chains and "
        "nested replies, then adds nearby/topic-related recent archived messages within limits. "
        "Params: chat_id, message_id, max_messages=50 (max 100), include_reply_chain=true, "
        "include_recent_messages=true, optional lookback_hours. Returns chronological deduplicated "
        "messages with original message ids, incomplete_context and missing_message_ids when a "
        "parent is not archived. Uses Persona's local archive only (never Bot API history)."
    ),
    "rank_members_by_song_taste": (
        "Find the most tasteful/most-liked music-sharer(s) in a year or period. Use this for "
        "'most tasteful member', 'best music taste', 'whose songs were rated best', 'top sender' "
        "and similar requests. Ranks members by the smoothed star-rating quality of songs they "
        "shared: each rated song counts equally through its own average rating, then the member's "
        "mean-of-song-averages is smoothed with the Bayesian formula using total votes and the "
        "global song average. Each member "
        "row includes user_id, name, username, mention_handle (@username when set), mention_url "
        "(tg://user?id=... for a real Telegram mention), votes, average_rating, score, songs_count "
        "and top_songs (with clickable song links). Params: optional year/start_date/end_date, "
        "minimum_votes=10, limit=5, top_songs=3. Unrated songs are excluded from calculations; "
        "songs_count is the total songs shared and rated_songs_count is the count used. Sort is "
        "score desc then total votes desc. For a request to rank members by the mean Bayesian score "
        "of their TOP 5 songs, pass top_rated_songs=5, minimum_rated_songs=5, minimum_votes=0, "
        "prior_votes=10, top_songs=3, limit=3. In that mode each song gets its own Bayesian score "
        "and the member score is the mean of their selected top song scores. Do not manually "
        "aggregate with filter_database."
    ),
    "rank_most_active_members": (
        "Rank members by the total number of songs they shared (including unvoted songs) in a "
        "year or period. Use for 'most active members', 'who sent the most songs', 'top senders' "
        "and similar requests instead of manually aggregating with filter_database. Returns "
        "user_id, name, username, mention_handle, mention_url and songs_count. Params: optional "
        "year/start_date/end_date, limit=10."
    ),
    "rank_songs_weighted": (
        "Rank songs with a weighted rating formula that balances average score with vote count. "
        "Use this for 'best songs of the year', 'top rated with at least N votes', 'Bayesian score' "
        "or any request using votes, average rating and a global chart average. Computes "
        "score=(votes/(votes+prior_votes))*average_rating+(prior_votes/(votes+prior_votes))*global_average_rating, "
        "where global_average_rating is the mean of average ratings of all rated songs. Unvoted songs "
        "are excluded; sort is score desc then votes desc. Params: optional year/start_date/end_date "
        "(filters when songs were added), optional sender_id/sender_username to restrict to one "
        "member's shares, min_votes=1, prior_votes=10, limit=20 (max 100). Returns ranked rows with "
        "title, artist, votes, average_rating, score, clickable Telegram link, sender_name, "
        "sender_username and the global average used."
    ),
    "get_all_pinned_messages": (
        "Use this for ANY question about pinned messages in the Telegram group/chat "
        "('what is pinned?', 'چی پین شده؟', pinned history). No parameters. Returns pins "
        "observed by Persona with status. Do NOT use filter_database table 'pins' for this; "
        "'pins' is a legacy music-chart song-pin table, not group message pins. Telegram "
        "Bot API does not expose old pins; only observed pins and getChat-synced current pins appear."
    ),
    "pin_group_message": (
        "Pin a group message using Telegram Bot API pinChatMessage with disable_notification=true. "
        "Requires chat_id and message_id. The bot must be an administrator with pin permission. "
        "Only call when the user explicitly asks to pin a specific message; ask for confirmation "
        "first if they did not. Returns structured success/failure; never assumes success if rejected."
    ),
    "get_member_context": (
        "Get known context about a group member: Telegram id/username/name from Bot API or archived "
        "messages, their recent archived messages and inferred frequent topics. Provide chat_id and "
        "either user_id or username. Telegram Bot API does not expose member bios, so bio is returned "
        "as unavailable instead of being invented. Never produces psychological diagnoses."
    ),
    "summarize_conversation": (
        "Summarize archived conversation (optionally date range, topic and sender_id) through the "
        "configured LLM. Returns summary, decisions, unanswered_questions, action_items and referenced "
        "message ids/timestamps. Chunks large conversations; only archived Persona messages are used."
    ),
    "create_reminder": (
        "Schedule a persistent reminder delivered to chat_id by the backend scheduler. Params: "
        "chat_id, message, remind_at (ISO-8601; naive times use timezone or configured default), "
        "optional user_id, timezone, recurrence (once/daily/weekly). Validates timezone/date and "
        "never assumes UTC silently."
    ),
    "get_reminders": (
        "List persisted reminders. Optional filters: chat_id, user_id, status "
        "(pending/sending/delivered/failed/cancelled), limit default 50 max 100."
    ),
    "cancel_reminder": (
        "Cancel a pending reminder by reminder_id (optionally verify chat_id). "
        "A delivered reminder cannot be cancelled."
    ),
    "web_search": (
        "Use for current web information: prices/exchange rates like 'قیمت دلار امروز', news, "
        "general knowledge or 'search the web/سرچ کن'. Calls the local DuckDuckGo MCP server "
        "(search tool). Params: query, num_results=5 (max 10). Returns concise titles, full URLs, "
        "snippets and source URLs for citation. Empty results are not errors; rate-limit or "
        "unavailable-server errors are returned explicitly and should be relayed."
    ),
    "fetch_webpage": (
        "Fetch readable main webpage content through the local DuckDuckGo MCP server "
        "(fetch_content tool). Params: url, max_chars=8000 (max 20000). Returns the original URL, "
        "page title when available, cleaned main content and truncation flag. Private/internal "
        "URLs are blocked; timeouts, redirects and unsupported content return structured errors."
    ),
    "generate_topic": (
        "Generate, save, publish and silently pin one new original discussion topic in the "
        "group chat. Uses the adaptive topic prompt and previous-topic history to avoid repeats. "
        "Params: chat_id, optional request (e.g. subject/constraints or 'change the topic'), "
        "optional change_topic=true to explicitly request a different topic from the current one. "
        "Never publishes JSON or metadata; returns structured topic id/title/status/pin result."
    ),
    "execute_python": (
        "Execute Python code inside an isolated E2B sandbox (never on the Persona server). "
        "Params: code, timeout (default 15s, strict max 30s). Only use when the user explicitly asks "
        "to run Python code. Returns status, stdout, stderr, error and artifact metadata. Network is "
        "disabled where supported; no host env/files/DB are exposed."
    ),
}

# Simple JSON schemas intentionally use flat parameters.
_PARAM_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "search_chat_history": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer", "description": "Optional chat id. Defaults to the current chat when called from a group."},
            "sender": {"type": "string", "description": "Username/name or display-name substring."},
            "sender_id": {"type": "integer", "description": "Exact Telegram user id."},
            "query": {"type": "string", "description": "Keywords or phrase; Persian/Arabic normalization applied."},
            "start_date": {"type": "string", "description": "ISO-8601 start date/time."},
            "end_date": {"type": "string", "description": "ISO-8601 end date/time."},
            "reply_to_message_id": {"type": "integer", "description": "Only replies to this message id."},
            "message_type": {"type": "string", "description": "e.g. text, photo, service_pin."},
            "limit": {"type": "integer", "default": 20, "description": "Default 20, max 100."},
            "offset": {"type": "integer", "default": 0},
        },
        "required": [],
    },
    "get_message_context": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer"},
            "message_id": {"type": "integer"},
            "before": {"type": "integer", "default": 5},
            "after": {"type": "integer", "default": 5},
        },
        "required": ["chat_id", "message_id"],
    },
    "get_discussion_context": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer"},
            "message_id": {"type": "integer"},
            "max_messages": {
                "type": "integer",
                "default": 50,
                "minimum": 1,
                "maximum": 100,
            },
            "include_reply_chain": {"type": "boolean", "default": True},
            "include_recent_messages": {"type": "boolean", "default": True},
            "lookback_hours": {
                "type": "number",
                "description": "Optional positive lookback window in hours for nearby/recent context.",
            },
        },
        "required": ["chat_id", "message_id"],
    },
    "rank_members_by_song_taste": {
        "type": "object",
        "properties": {
            "year": {"type": "integer", "description": "Optional calendar year filter on when songs were added."},
            "start_date": {"type": "string", "description": "Optional ISO-8601 start bound on song created_at."},
            "end_date": {"type": "string", "description": "Optional ISO-8601 end bound on song created_at."},
            "minimum_votes": {"type": "integer", "default": 10, "description": "Minimum total votes across the member's rated songs."},
            "limit": {"type": "integer", "default": 5, "description": "Members to return, max 100."},
            "top_songs": {"type": "integer", "default": 3, "description": "Best songs to include per member (0-10)."},
            "prior_votes": {"type": "number", "default": 10, "description": "Smoothing weight; normally 10."},
            "top_rated_songs": {"type": "integer", "default": 0, "description": "If >0, use mean Bayesian score of the member's top N songs as final score."},
            "minimum_rated_songs": {"type": "integer", "default": 0, "description": "Minimum rated songs required when top_rated_songs is used."},
        },
        "required": [],
    },
    "rank_most_active_members": {
        "type": "object",
        "properties": {
            "year": {"type": "integer", "description": "Optional calendar year filter on when songs were shared."},
            "start_date": {"type": "string", "description": "Optional ISO-8601 start bound."},
            "end_date": {"type": "string", "description": "Optional ISO-8601 end bound."},
            "limit": {"type": "integer", "default": 10, "description": "Members to return, max 100."},
        },
        "required": [],
    },
    "rank_songs_weighted": {
        "type": "object",
        "properties": {
            "year": {"type": "integer", "description": "Optional calendar year filter on when songs were added."},
            "start_date": {"type": "string", "description": "Optional ISO-8601 start bound on song created_at."},
            "end_date": {"type": "string", "description": "Optional ISO-8601 end bound on song created_at."},
            "sender_id": {"type": "integer", "description": "Optional Telegram user id to restrict to one sender."},
            "sender_username": {"type": "string", "description": "Optional sender username (without @)."},
            "min_votes": {"type": "integer", "default": 1, "description": "Minimum votes required; unvoted songs are always excluded."},
            "prior_votes": {"type": "number", "default": 10, "description": "Smoothing weight from the formula; normally 10."},
            "limit": {"type": "integer", "default": 20, "description": "Rows to return, max 100."},
        },
        "required": [],
    },
    "get_all_pinned_messages": {"type": "object", "properties": {}, "required": []},
    "pin_group_message": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer"},
            "message_id": {"type": "integer"},
        },
        "required": ["chat_id", "message_id"],
    },
    "get_member_context": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer"},
            "user_id": {"type": "integer", "description": "Provide user_id or username."},
            "username": {"type": "string", "description": "Provide username or user_id; @ optional."},
            "include_recent_messages": {"type": "boolean", "default": True},
            "recent_message_limit": {"type": "integer", "default": 20},
        },
        "required": ["chat_id"],
    },
    "summarize_conversation": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer"},
            "start_date": {"type": "string"},
            "end_date": {"type": "string"},
            "topic": {"type": "string"},
            "sender_id": {"type": "integer"},
        },
        "required": ["chat_id"],
    },
    "create_reminder": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer"},
            "message": {"type": "string"},
            "remind_at": {"type": "string", "description": "ISO-8601 date/time."},
            "user_id": {"type": "integer"},
            "timezone": {"type": "string", "description": "IANA timezone, e.g. Asia/Tehran."},
            "recurrence": {"type": "string", "enum": ["once", "daily", "weekly"]},
        },
        "required": ["chat_id", "message", "remind_at"],
    },
    "get_reminders": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer"},
            "user_id": {"type": "integer"},
            "status": {"type": "string"},
            "limit": {"type": "integer", "default": 50},
        },
        "required": [],
    },
    "cancel_reminder": {
        "type": "object",
        "properties": {
            "reminder_id": {"type": "integer"},
            "chat_id": {"type": "integer"},
        },
        "required": ["reminder_id"],
    },
    "web_search": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "num_results": {"type": "integer", "default": 5},
        },
        "required": ["query"],
    },
    "fetch_webpage": {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "max_chars": {"type": "integer", "default": 8000},
        },
        "required": ["url"],
    },
    "generate_topic": {
        "type": "object",
        "properties": {
            "chat_id": {"type": "integer", "description": "Chat/group id to publish the topic in."},
            "request": {"type": "string", "description": "Optional subject/constraints or change-topic request."},
            "change_topic": {"type": "boolean", "default": False, "description": "Ask for a genuinely different topic from the current one."},
        },
        "required": ["chat_id"],
    },
    "execute_python": {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "timeout": {"type": "integer", "description": "Seconds, default 15, max 30."},
        },
        "required": ["code"],
    },
}


def tool_names() -> List[str]:
    return list(_PARAM_SCHEMAS.keys())


def openai_tools() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": TOOL_DESCRIPTIONS[name],
                "parameters": _PARAM_SCHEMAS[name],
            },
        }
        for name in tool_names()
    ]


_ALLOWED_ARGS: Dict[str, set] = {
    name: set(schema.get("properties", {}).keys())
    for name, schema in _PARAM_SCHEMAS.items()
}

# Extra accepted aliases for naturally phrased arguments.
_ALIASES: Dict[str, Dict[str, str]] = {
    "rank_members_by_song_taste": {"min_votes": "minimum_votes"},
}


async def _call_sync_tool(fn: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    return fn(**kwargs)


async def execute_assistant_tool(
    name: str,
    arguments: Any = None,
    *,
    context: Optional[Dict[str, Any]] = None,
) -> Any:
    """Execute one assistant tool (sync or async) and return a dict."""
    if arguments is None:
        args: Dict[str, Any] = {}
    elif isinstance(arguments, str):
        if not arguments.strip():
            args = {}
        else:
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError as exc:
                return error_result(f"Tool arguments are not valid JSON: {exc.msg}")
            if not isinstance(parsed, dict):
                return error_result("Tool arguments must be a JSON object")
            args = parsed
    elif isinstance(arguments, dict):
        args = dict(arguments)
    else:
        return error_result("Tool arguments must be a JSON object")

    if name not in _PARAM_SCHEMAS:
        return error_result(
            f"Unknown tool '{name}'",
            available_tools=tool_names(),
        )

    ctx = context or {}
    # Default context chat for chat-scoped tools when the model omitted it.
    chat_context_names = {
        "search_chat_history",
        "get_message_context",
        "get_discussion_context",
        "pin_group_message",
        "get_member_context",
        "summarize_conversation",
        "create_reminder",
        "get_reminders",
        "cancel_reminder",
        "generate_topic",
    }
    if name in chat_context_names and args.get("chat_id") is None and ctx.get("chat_id") is not None:
        if name in {"search_chat_history", "get_message_context", "get_discussion_context", "pin_group_message", "get_member_context", "summarize_conversation", "create_reminder", "get_reminders", "generate_topic"}:
            args["chat_id"] = ctx["chat_id"]
    if (
        name == "get_discussion_context"
        and args.get("message_id") is None
        and ctx.get("message_id") is not None
    ):
        args["message_id"] = ctx["message_id"]

    # Normalize aliases for naturally phrased arguments.
    for old, new in _ALIASES.get(name, {}).items():
        if old in args:
            value = args.pop(old)
            if new not in args or args[new] in (None, ""):
                args[new] = value

    allowed = _ALLOWED_ARGS[name]
    unknown = sorted(key for key in args if key not in allowed)
    if unknown:
        return error_result(
            f"Unsupported argument(s): {', '.join(unknown)}",
            supported_arguments=sorted(allowed),
        )

    try:
        if name == "search_chat_history":
            return search_chat_history(**args)
        if name == "get_message_context":
            return get_message_context(**args)
        if name == "get_discussion_context":
            return get_discussion_context(**args)
        if name == "rank_members_by_song_taste":
            return rank_members_by_song_taste(**args)
        if name == "rank_most_active_members":
            return rank_most_active_members(**args)
        if name == "rank_songs_weighted":
            return rank_songs_weighted(**args)
        if name == "get_all_pinned_messages":
            return get_all_pinned_messages(**args)
        if name == "pin_group_message":
            return await pin_group_message(**args)
        if name == "get_member_context":
            return get_member_context(**args)
        if name == "summarize_conversation":
            return await summarize_conversation(**args)
        if name == "create_reminder":
            if "created_by_id" not in args and ctx.get("user_id") is not None:
                args["created_by_id"] = ctx.get("user_id")
            return create_reminder(**args)
        if name == "get_reminders":
            return get_reminders(**args)
        if name == "cancel_reminder":
            return cancel_reminder(**args)
        if name == "web_search":
            return await web_search(**args)
        if name == "fetch_webpage":
            return await fetch_webpage(**args)
        if name == "execute_python":
            return await execute_python(**args)
        if name == "generate_topic":
            from bot.topic_scheduler import generate_topic_tool

            if ctx.get("user_id") is not None:
                args["requested_by_user_id"] = ctx.get("user_id")
            return await generate_topic_tool(**args)
        return error_result(f"Tool '{name}' is not implemented")
    except TypeError as exc:
        return error_result(f"Invalid arguments for {name}: {exc}")
    except Exception as exc:
        return error_result(f"Tool {name} failed: {type(exc).__name__}")


_SYNC_DISPATCH = {
    "search_chat_history",
    "get_message_context",
    "get_discussion_context",
    "rank_members_by_song_taste",
    "rank_most_active_members",
    "rank_songs_weighted",
    "get_all_pinned_messages",
    "get_member_context",
    "create_reminder",
    "get_reminders",
    "cancel_reminder",
}


def execute_assistant_tool_sync(name: str, arguments: Any = None) -> Any:
    """Synchronous dispatcher used by the legacy test helper.

    Async-only tools require :func:`execute_assistant_tool` from an event loop;
    they return a clear error rather than running code in a hidden loop.
    """
    if name not in _PARAM_SCHEMAS:
        return error_result(f"Unknown tool '{name}'", available_tools=tool_names())
    if name not in _SYNC_DISPATCH:
        return error_result(
            f"Tool '{name}' is asynchronous; call it from the async agent/MCP server",
            tool=name,
        )
    # Build a temporary loop-safe coroutine by calling the sync function path
    # through asyncio when no loop is running.
    return asyncio.run(execute_assistant_tool(name, arguments))
