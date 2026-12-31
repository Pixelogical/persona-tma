"""MCP server exposing the read-only Persona database tools.

Run with::

    python -m database_tools.mcp_server

The server uses the MCP stdio transport and exposes exactly two tools:
``get_database_schema`` and ``filter_database``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

try:  # MCP SDK 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except ImportError:  # MCP SDK 2.x renamed FastMCP to MCPServer
    from mcp.server.mcpserver import MCPServer as _MCPServer

try:  # normal package import
    from .definitions import (
        FILTER_DATABASE_DESCRIPTION,
        GET_DATABASE_SCHEMA_DESCRIPTION,
    )
    from .engine import (
        filter_database as _filter_database,
        get_database_schema as _get_database_schema,
    )
except ImportError:  # direct script execution: python database_tools/mcp_server.py
    from database_tools.definitions import (
        FILTER_DATABASE_DESCRIPTION,
        GET_DATABASE_SCHEMA_DESCRIPTION,
    )
    from database_tools.engine import (
        filter_database as _filter_database,
        get_database_schema as _get_database_schema,
    )

from assistant_tools.registry import TOOL_DESCRIPTIONS as _ASSISTANT_DESCRIPTIONS
from assistant_tools.history import (
    search_chat_history as _search_chat_history,
    get_message_context as _get_message_context,
    get_discussion_context as _get_discussion_context,
    get_all_pinned_messages as _get_all_pinned_messages,
    get_member_context as _get_member_context,
)
from assistant_tools.telegram_actions import pin_group_message as _pin_group_message
from assistant_tools.summarize import summarize_conversation as _summarize_conversation
from assistant_tools.reminders import (
    create_reminder as _create_reminder,
    get_reminders as _get_reminders,
    cancel_reminder as _cancel_reminder,
)
from assistant_tools.web import web_search as _web_search, fetch_webpage as _fetch_webpage
from assistant_tools.sandbox import execute_python as _execute_python
from bot.topic_scheduler import generate_topic_tool as _generate_topic_tool

mcp = _MCPServer(
    "persona-database",
    instructions=(
        "Read-only query tools for the Persona music chart SQLite database. "
        "Call get_database_schema first when unsure about tables or columns, "
        "then use filter_database with structured filters. Never generate SQL."
    ),
)


@mcp.tool(
    name="get_database_schema",
    description=GET_DATABASE_SCHEMA_DESCRIPTION,
)
def get_database_schema() -> Dict[str, Any]:
    """Return tables, columns, relationships, computed fields and examples."""
    return _get_database_schema()


@mcp.tool(
    name="filter_database",
    description=FILTER_DATABASE_DESCRIPTION,
)
def filter_database(
    table: str,
    filters: Optional[List[Dict[str, Any]]] = None,
    logic: str = "AND",
    fields: Optional[List[str]] = None,
    joins: Optional[List[str]] = None,
    aggregations: Optional[List[Dict[str, Any]]] = None,
    group_by: Optional[List[str]] = None,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
) -> Dict[str, Any]:
    """Safely filter and aggregate the read-only Persona database."""
    return _filter_database(
        table=table,
        filters=filters,
        logic=logic,
        fields=fields,
        joins=joins,
        aggregations=aggregations,
        group_by=group_by,
        sort_by=sort_by,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
    )


@mcp.tool(name="search_chat_history", description=_ASSISTANT_DESCRIPTIONS["search_chat_history"])
def search_chat_history(
    chat_id: Optional[int] = None,
    sender: Optional[str] = None,
    sender_id: Optional[int] = None,
    query: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    reply_to_message_id: Optional[int] = None,
    message_type: Optional[str] = None,
    limit: int = 20,
    offset: int = 0,
) -> Dict[str, Any]:
    return _search_chat_history(
        chat_id=chat_id,
        sender=sender,
        sender_id=sender_id,
        query=query,
        start_date=start_date,
        end_date=end_date,
        reply_to_message_id=reply_to_message_id,
        message_type=message_type,
        limit=limit,
        offset=offset,
    )


@mcp.tool(name="get_message_context", description=_ASSISTANT_DESCRIPTIONS["get_message_context"])
def get_message_context(
    chat_id: int,
    message_id: int,
    before: int = 5,
    after: int = 5,
) -> Dict[str, Any]:
    return _get_message_context(chat_id, message_id, before=before, after=after)


@mcp.tool(name="get_discussion_context", description=_ASSISTANT_DESCRIPTIONS["get_discussion_context"])
def get_discussion_context(
    chat_id: int,
    message_id: int,
    max_messages: int = 50,
    include_reply_chain: bool = True,
    include_recent_messages: bool = True,
    lookback_hours: Optional[float] = None,
) -> Dict[str, Any]:
    return _get_discussion_context(
        chat_id,
        message_id,
        max_messages=max_messages,
        include_reply_chain=include_reply_chain,
        include_recent_messages=include_recent_messages,
        lookback_hours=lookback_hours,
    )


@mcp.tool(name="get_all_pinned_messages", description=_ASSISTANT_DESCRIPTIONS["get_all_pinned_messages"])
def get_all_pinned_messages() -> Dict[str, Any]:
    return _get_all_pinned_messages()


@mcp.tool(name="pin_group_message", description=_ASSISTANT_DESCRIPTIONS["pin_group_message"])
async def pin_group_message(chat_id: int, message_id: int) -> Dict[str, Any]:
    return await _pin_group_message(chat_id, message_id)


@mcp.tool(name="get_member_context", description=_ASSISTANT_DESCRIPTIONS["get_member_context"])
def get_member_context(
    chat_id: int,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    include_recent_messages: bool = True,
    recent_message_limit: int = 20,
) -> Dict[str, Any]:
    return _get_member_context(
        chat_id,
        user_id=user_id,
        username=username,
        include_recent_messages=include_recent_messages,
        recent_message_limit=recent_message_limit,
    )


@mcp.tool(name="summarize_conversation", description=_ASSISTANT_DESCRIPTIONS["summarize_conversation"])
async def summarize_conversation(
    chat_id: int,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    topic: Optional[str] = None,
    sender_id: Optional[int] = None,
) -> Dict[str, Any]:
    return await _summarize_conversation(
        chat_id,
        start_date=start_date,
        end_date=end_date,
        topic=topic,
        sender_id=sender_id,
    )


@mcp.tool(name="create_reminder", description=_ASSISTANT_DESCRIPTIONS["create_reminder"])
def create_reminder(
    chat_id: int,
    message: str,
    remind_at: str,
    user_id: Optional[int] = None,
    timezone: Optional[str] = None,
    recurrence: Optional[str] = None,
) -> Dict[str, Any]:
    return _create_reminder(
        chat_id,
        message,
        remind_at,
        user_id=user_id,
        timezone=timezone,
        recurrence=recurrence,
    )


@mcp.tool(name="get_reminders", description=_ASSISTANT_DESCRIPTIONS["get_reminders"])
def get_reminders(
    chat_id: Optional[int] = None,
    user_id: Optional[int] = None,
    status: Optional[str] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    return _get_reminders(
        chat_id=chat_id, user_id=user_id, status=status, limit=limit
    )


@mcp.tool(name="cancel_reminder", description=_ASSISTANT_DESCRIPTIONS["cancel_reminder"])
def cancel_reminder(reminder_id: int, chat_id: Optional[int] = None) -> Dict[str, Any]:
    return _cancel_reminder(reminder_id, chat_id=chat_id)


@mcp.tool(name="web_search", description=_ASSISTANT_DESCRIPTIONS["web_search"])
async def web_search(query: str, num_results: int = 5) -> Dict[str, Any]:
    return await _web_search(query, num_results)


@mcp.tool(name="fetch_webpage", description=_ASSISTANT_DESCRIPTIONS["fetch_webpage"])
async def fetch_webpage(url: str, max_chars: int = 8000) -> Dict[str, Any]:
    return await _fetch_webpage(url, max_chars)


@mcp.tool(name="generate_topic", description=_ASSISTANT_DESCRIPTIONS["generate_topic"])
async def generate_topic(
    chat_id: int,
    request: str = "",
    change_topic: bool = False,
) -> Dict[str, Any]:
    return await _generate_topic_tool(
        chat_id, request, change_topic=change_topic
    )


@mcp.tool(name="execute_python", description=_ASSISTANT_DESCRIPTIONS["execute_python"])
async def execute_python(code: str, timeout: Optional[int] = None) -> Dict[str, Any]:
    return await _execute_python(code, timeout=timeout)


server = mcp


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
