"""Convenience entry point for the Persona assistant MCP server.

Usage:
    python mcp_server.py
"""
from database_tools.mcp_server import (  # noqa: F401
    cancel_reminder,
    create_reminder,
    execute_python,
    fetch_webpage,
    filter_database,
    generate_topic,
    get_all_pinned_messages,
    get_database_schema,
    get_discussion_context,
    get_member_context,
    get_message_context,
    get_reminders,
    main,
    mcp,
    pin_group_message,
    search_chat_history,
    server,
    summarize_conversation,
    web_search,
)

if __name__ == "__main__":
    main()
