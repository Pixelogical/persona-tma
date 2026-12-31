"""LLM-facing tool descriptions and execution helpers.

These definitions are shared by the MCP server and the Telegram group-command
agent so both surfaces expose exactly the same tools and contracts.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from .engine import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SUPPORTED_AGGREGATIONS,
    SUPPORTED_LOGIC,
    SUPPORTED_OPERATORS,
    filter_database,
    get_database_schema,
)

FILTER_DATABASE_DESCRIPTION = f"""Query and filter the read-only Persona SQLite database.

WHEN TO USE
- Use this tool whenever a user asks for songs, artists, ratings, votes, users,
  playlists, pins, comments, counts, rankings, statistics, or any data lookup.
- Never ask the user for SQL and never write SQL yourself. Call
  get_database_schema first if you are not sure which table, column,
  relationship, computed field or operator to use.
- This tool is strictly read-only: it cannot insert, update, delete or change
  the schema.

HOW TO BUILD CALLS
- Required: `table` — one of the table names returned by get_database_schema.
- Optional `fields` — list of fields to return. Defaults to all queryable
  columns of `table`. You may use bare columns (title), relation-qualified
  columns (sender.username), computed fields (average_rating, votes_count), or
  aggregation aliases.
- Optional `filters` — list of objects {{"field": ..., "op": ..., "value": ...}}.
  Allowed operators: {", ".join(SUPPORTED_OPERATORS)}.
  `contains`, `starts_with` and `ends_with` operate on text; `in` / `not_in`
  need a non-empty list; `between` needs [low, high]; `is_null` / `is_not_null`
  need no value.
- Optional `logic` — "AND" (default) or "OR" for combining filters.
- Optional `joins` — relationship names from get_database_schema (for example
  "sender" or "votes"). You usually do NOT need this: relation-qualified fields
  such as "votes.value" or "sender.username" auto-join their relationship.
- Optional `aggregations` — list of {{"function": "count|avg|sum|min|max",
  "field": "column or relation.column or *", "alias": "output_name"}}. Aliases
  are optional; output names are always returned.
- Optional `group_by` — list of fields. When aggregations/computed fields are
  used and group_by is omitted, the table primary key is grouped automatically,
  which is ideal for "songs with average rating and vote count".
- Optional `sort_by` — a field or aggregation alias to sort by (for example
  average_rating or song_count). `sort_order` is "asc" (default) or "desc".
- Optional `limit` and `offset` — pagination. Default limit is {DEFAULT_LIMIT};
  maximum is {MAX_LIMIT}. Check `has_more` to know whether more rows exist.

COMMON SINGLE-CALL PATTERNS
- Search songs by artist: table songs, filters [{{"field":"artist","op":"contains","value":"Hayedeh"}}].
- Top-rated songs: table songs, fields [id,title,artist,average_rating,votes_count],
  filters [{{"field":"votes_count","op":">=","value":1}}],
  sort_by average_rating, sort_order desc.
- Songs without votes: table songs, filters [{{"field":"votes_count","op":"=","value":0}}].
- Songs shared by a user: table songs, filters [{{"field":"sender.username","op":"=","value":"alice"}}].
- User song counts: table users, fields [id,username,shared_songs_count],
  sort_by shared_songs_count, sort_order desc.
- Top voters: table users, fields [id,username,votes_cast_count],
  sort_by votes_cast_count, sort_order desc.

RESULTS AND ERRORS
- Success shape: {{"success": true, "table": "...", "count": N,
  "results": [...], "has_more": false}}.
- Empty results are NOT errors: success is true with count 0. Tell the user
  that no matching rows exist and consider relaxing filters.
- Validation errors return {{"success": false, "error": "...", ...}} and may
  include available tables, columns, relationships or supported_operators.
  Read the error, correct the arguments and try again; do not pretend data
  exists or retry the exact same invalid call.
- Never expose internal identifiers/hidden columns; only use fields shown by
  get_database_schema.
- If the user's request needs a mutation (rating, editing, deleting), explain
  that this tool is read-only and cannot do it.
"""

GET_DATABASE_SCHEMA_DESCRIPTION = """Return a compact, LLM-friendly description of the Persona SQLite database schema.

WHEN TO USE
- Call this first when you need to know available tables, queryable columns,
  relationships, computed fields, supported operators, supported aggregations
  or example filter_database calls.
- Also call it after a filter_database validation error if you are unsure which
  table/column/relationship name is valid.
- This tool takes no arguments and is read-only.

WHAT IT RETURNS
- `tables`: every allowed table with a human description, primary key,
  queryable columns (name, type, description), computed fields and named
  relationships. Some internal/sensitive columns are intentionally omitted.
- `relationships`: join edges discovered from foreign keys. In filter_database
  use a relationship name as a field prefix (relation.column), or put it in
  `joins` to include related rows.
- `computed_fields`: shortcuts that automatically join and aggregate related
  rows — for example songs.average_rating, songs.votes_count,
  users.shared_songs_count, users.votes_cast_count, playlists.songs_count.
- `operators`: exact allowed filter operators and their meanings.
- `aggregations`: count, avg, sum, min, max for custom aggregations.
- `logic`: AND / OR.
- `defaults`: default limit, maximum limit, default logic and sort order.
- `examples`: ready-to-use filter_database argument objects for common requests.

HOW TO USE THE SCHEMA
- Build filter_database calls using ONLY table, column, computed-field,
  relationship and operator names returned here.
- Use computed fields directly in `fields`, `filters` and `sort_by`; you do not
  need to construct joins or group_by manually for them.
- Use relation.column (for example votes.value or sender.username) to query a
  related table; the relationship is auto-joined.
- Prefer specific filters and small limits. Use `has_more` and `offset` to
  paginate rather than requesting huge result sets.

RESULTS AND ERRORS
- Success returns a JSON-compatible object with success=true and the sections
  above. If schema inspection fails, success=false and an error string explain
  why.
"""

FILTER_DATABASE_PARAMETERS: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "table": {
            "type": "string",
            "description": "Table to query. Must be a table name returned by get_database_schema.",
        },
        "filters": {
            "type": "array",
            "description": (
                "List of filter objects. Each object needs field, op and (except "
                "for is_null/is_not_null) value. All filters are combined using logic."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "field": {
                        "type": "string",
                        "description": "Column, relation.column or computed field.",
                    },
                    "op": {
                        "type": "string",
                        "enum": list(SUPPORTED_OPERATORS),
                        "description": "Comparison operator.",
                    },
                    "value": {
                        "description": (
                            "Scalar value; list for in/not_in; [low, high] for "
                            "between; omitted/ignored for is_null/is_not_null."
                        )
                    },
                },
                "required": ["field", "op"],
            },
        },
        "logic": {
            "type": "string",
            "enum": list(SUPPORTED_LOGIC),
            "default": "AND",
            "description": "How to combine multiple filters: AND (default) or OR.",
        },
        "fields": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Fields to return. Supports base columns, relation.column, computed "
                "fields and aggregation aliases. Omit for all base columns."
            ),
        },
        "joins": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Relationship names to LEFT JOIN explicitly. Usually unnecessary "
                "because relation.column fields and computed fields auto-join."
            ),
        },
        "aggregations": {
            "type": "array",
            "description": (
                "Optional aggregate expressions. Without group_by the base table "
                "primary key is grouped automatically."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "function": {
                        "type": "string",
                        "enum": list(SUPPORTED_AGGREGATIONS),
                    },
                    "field": {
                        "type": "string",
                        "description": "Column, relation.column, or * for count.",
                    },
                    "alias": {
                        "type": "string",
                        "description": "Output field name (optional).",
                    },
                },
                "required": ["function", "field"],
            },
        },
        "group_by": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Fields to GROUP BY. Optional; defaults to base table primary key "
                "when aggregations/computed fields are used."
            ),
        },
        "sort_by": {
            "type": "string",
            "description": "Column, relation.column, computed field or aggregation alias to sort by.",
        },
        "sort_order": {
            "type": "string",
            "enum": ["asc", "desc"],
            "default": "asc",
            "description": "Sort direction.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_LIMIT,
            "default": DEFAULT_LIMIT,
            "description": f"Maximum rows to return (default {DEFAULT_LIMIT}, max {MAX_LIMIT}).",
        },
        "offset": {
            "type": "integer",
            "minimum": 0,
            "default": 0,
            "description": "Rows to skip for pagination.",
        },
    },
    "required": ["table"],
}

GET_DATABASE_SCHEMA_PARAMETERS: Dict[str, Any] = {
    "type": "object",
    "properties": {},
    "required": [],
}


def _base_openai_tools() -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "get_database_schema",
                "description": GET_DATABASE_SCHEMA_DESCRIPTION,
                "parameters": GET_DATABASE_SCHEMA_PARAMETERS,
            },
        },
        {
            "type": "function",
            "function": {
                "name": "filter_database",
                "description": FILTER_DATABASE_DESCRIPTION,
                "parameters": FILTER_DATABASE_PARAMETERS,
            },
        },
    ]


def openai_tools() -> List[Dict[str, Any]]:
    """Return all OpenAI/OpenAI-compatible function-tool definitions."""
    from assistant_tools.registry import openai_tools as assistant_tools

    return _base_openai_tools() + assistant_tools()


def _base_tool_names() -> List[str]:
    return ["get_database_schema", "filter_database"]


def _parse_tool_arguments(arguments: Any):
    if arguments is None:
        return {}, None
    if isinstance(arguments, str):
        if not arguments.strip():
            return {}, None
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError as exc:
            return None, {
                "success": False,
                "error": f"Tool arguments are not valid JSON: {exc.msg}",
            }
        if not isinstance(parsed, dict):
            return None, {
                "success": False,
                "error": "Tool arguments must be a JSON object",
            }
        return parsed, None
    if isinstance(arguments, dict):
        return dict(arguments), None
    return None, {"success": False, "error": "Tool arguments must be a JSON object"}


def _execute_base_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "get_database_schema":
        return get_database_schema()

    allowed = {
        "table",
        "filters",
        "logic",
        "fields",
        "joins",
        "aggregations",
        "group_by",
        "sort_by",
        "sort_order",
        "limit",
        "offset",
    }
    unknown = sorted(set(args) - allowed)
    if unknown:
        return {
            "success": False,
            "error": f"Unsupported argument(s): {', '.join(unknown)}",
            "supported_arguments": sorted(allowed),
        }
    if "table" not in args:
        return {
            "success": False,
            "error": "'table' is required",
            "available_tables": sorted(
                (get_database_schema().get("tables") or {}).keys()
            ),
        }
    return filter_database(**args)


def execute_tool(name: str, arguments: Any = None) -> Dict[str, Any]:
    """Execute one named tool call locally (sync helper) and return JSON-safe dict."""
    from assistant_tools.registry import execute_assistant_tool_sync, tool_names

    if name not in set(_base_tool_names()) | set(tool_names()):
        return {
            "success": False,
            "error": f"Unknown tool '{name}'",
            "available_tools": _base_tool_names() + tool_names(),
        }
    args, parse_error = _parse_tool_arguments(arguments)
    if parse_error is not None:
        return parse_error
    if name in _base_tool_names():
        return _execute_base_tool(name, args)
    return execute_assistant_tool_sync(name, args)


async def execute_tool_async(
    name: str,
    arguments: Any = None,
    *,
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Async dispatcher used by the LLM agent for every tool including actions."""
    from assistant_tools.registry import (
        execute_assistant_tool,
        tool_names as assistant_tool_names,
    )

    if name not in set(_base_tool_names()) | set(assistant_tool_names()):
        return {
            "success": False,
            "error": f"Unknown tool '{name}'",
            "available_tools": _base_tool_names() + assistant_tool_names(),
        }
    args, parse_error = _parse_tool_arguments(arguments)
    if parse_error is not None:
        return parse_error
    if name in _base_tool_names():
        return _execute_base_tool(name, args)
    return await execute_assistant_tool(name, args, context=context)
