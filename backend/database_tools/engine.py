"""Read-only, allowlisted filtering over the Persona SQLite database.

The public API is intentionally small:

* :func:`get_database_schema` returns a compact, LLM-friendly description of
  tables, columns, relationships, computed fields, operators and examples.
* :func:`filter_database` executes a structured query without ever accepting
  raw SQL from the caller.

All identifiers are validated against metadata read from the database itself.
Values are always bound as SQL parameters.  Connections are opened read-only.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

from config import BASE_DIR, settings

MAX_LIMIT = 100
DEFAULT_LIMIT = 20
QUERY_TIMEOUT_SECONDS = 2.0
MAX_SQL_VM_STEPS = 2_000_000

SUPPORTED_OPERATORS: Tuple[str, ...] = (
    "=",
    "!=",
    ">",
    ">=",
    "<",
    "<=",
    "contains",
    "starts_with",
    "ends_with",
    "in",
    "not_in",
    "is_null",
    "is_not_null",
    "between",
)
SUPPORTED_AGGREGATIONS: Tuple[str, ...] = ("count", "avg", "sum", "min", "max")
SUPPORTED_LOGIC = ("AND", "OR")

# Columns that are deliberately never exposed by the query tool.  They are
# internal Telegram identifiers rather than useful chart data.
SENSITIVE_COLUMNS: Dict[str, set] = {
    "songs": {"file_id"},
}

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

TABLE_DESCRIPTIONS: Dict[str, str] = {
    "users": "Telegram users who share or rate songs, including public profile fields and points.",
    "songs": "Music tracks shared in the Persona group, with metadata, tags and Last.fm enrichment.",
    "votes": "Star ratings (1-5) cast by users on songs; one vote per user per song.",
    "playlists": "User-created playlists.",
    "playlist_songs": "Ordered join table linking songs into playlists.",
    "pins": "LEGACY music-chart song pins (song_id + Telegram link). This is NOT Telegram group message pins; use get_all_pinned_messages for group pins.",
    "profile_comments": "Comments left on user profiles.",
    "chat_messages": "Persona's archive of observed Telegram group messages. Prefer search_chat_history/get_message_context tools over querying this table directly.",
    "pinned_messages": "Telegram group-message pin events observed by Persona (managed by get_all_pinned_messages / pin_group_message tools).",
    "reminders": "Persistent reminders managed by create_reminder/get_reminders/cancel_reminder tools.",
}

COLUMN_DESCRIPTIONS: Dict[str, Dict[str, str]] = {
    "users": {
        "id": "Telegram user id (primary key).",
        "username": "Telegram username without @, if set.",
        "first_name": "User's first name.",
        "last_name": "User's last name, if set.",
        "points": "Points earned from voting / chart activity.",
        "created_at": "When the user first appeared in the bot database.",
        "bio": "Short public profile biography.",
        "avatar": "Avatar file path/name.",
        "mbti": "MBTI personality type, or XXXX when unset.",
        "enneagram": "Enneagram type, or XwX when unset.",
        "socionics": "Socionics type, or XXX when unset.",
    },
    "songs": {
        "id": "Song id (primary key).",
        "file_unique_id": "Telegram file unique id for the audio.",
        "chat_id": "Telegram chat id where the song was shared.",
        "message_id": "Telegram message id of the original audio message.",
        "chat_username": "Public username of the chat, if any.",
        "title": "Song title.",
        "artist": "Performer or artist name.",
        "genre": "Legacy genre field; usually empty.",
        "duration": "Track duration in seconds.",
        "norm_key": "Normalized title|artist duplicate-detection key.",
        "listeners": "Last.fm global listener count, when enriched.",
        "cover_url": "Album cover image URL, when enriched.",
        "tags": "Comma-separated normalized genre tags.",
        "enriched_at": "Last Last.fm enrichment timestamp.",
        "sender_id": "User id of the person who shared the song (users.id).",
        "created_at": "When the song was added to the chart.",
    },
    "votes": {
        "id": "Vote id (primary key).",
        "song_id": "Rated song id (songs.id).",
        "user_id": "Voter user id (users.id).",
        "value": "Rating from 1 to 5 stars.",
        "created_at": "When the vote was cast / last updated.",
    },
    "playlists": {
        "id": "Playlist id (primary key).",
        "name": "Playlist name.",
        "owner_id": "Owner user id (users.id).",
        "created_at": "When the playlist was created.",
    },
    "playlist_songs": {
        "id": "Join row id (primary key).",
        "playlist_id": "Playlist id (playlists.id).",
        "song_id": "Song id (songs.id).",
        "position": "Ordering position inside the playlist.",
        "added_at": "When the song was added to the playlist.",
    },
    "pins": {
        "id": "Pin id (primary key).",
        "song_id": "Pinned song id (songs.id).",
        "pinned_by_id": "User id who pinned the song (users.id).",
        "link": "Telegram link to the original song message.",
        "created_at": "When the pin was created.",
    },
    "profile_comments": {
        "id": "Comment id (primary key).",
        "profile_user_id": "User whose profile was commented on (users.id).",
        "author_id": "User who wrote the comment (users.id).",
        "text": "Comment text.",
        "created_at": "When the comment was created.",
    },
}

# Computed fields are shortcuts for common aggregates.  Each definition is
# validated against the real schema before it is exposed; if the underlying
# relationship/column is absent, the computed field is simply omitted.
_COMPUTED_FIELD_DEFS: Dict[str, Dict[str, Dict[str, str]]] = {
    "songs": {
        "average_rating": {
            "function": "avg",
            "path": "votes.value",
            "description": "Average rating (1-5) across votes; null when the song has no votes.",
        },
        "votes_count": {
            "function": "count",
            "path": "votes.id",
            "description": "Number of votes cast on this song (0 when unvoted).",
        },
    },
    "users": {
        "shared_songs_count": {
            "function": "count",
            "path": "songs.id",
            "description": "Number of songs shared by this user.",
        },
        "votes_cast_count": {
            "function": "count",
            "path": "votes.id",
            "description": "Number of votes this user has cast.",
        },
    },
    "playlists": {
        "songs_count": {
            "function": "count",
            "path": "playlist_songs.id",
            "description": "Number of songs in this playlist.",
        },
    },
}

_OPERATOR_DESCRIPTIONS = {
    "=": "Exact equality.",
    "!=": "Not equal.",
    ">": "Greater than.",
    ">=": "Greater than or equal.",
    "<": "Less than.",
    "<=": "Less than or equal.",
    "contains": "Text contains the value (case-insensitive for ASCII).",
    "starts_with": "Text starts with the value.",
    "ends_with": "Text ends with the value.",
    "in": "Value is one of a non-empty list of values.",
    "not_in": "Value is none of a non-empty list of values.",
    "is_null": "Field is NULL (no value required).",
    "is_not_null": "Field is not NULL (no value required).",
    "between": "Inclusive range between two values [low, high].",
}

_AGGREGATION_DESCRIPTIONS = {
    "count": "Count matching rows/non-null values.",
    "avg": "Average of a numeric field.",
    "sum": "Sum of a numeric field.",
    "min": "Minimum value of a field.",
    "max": "Maximum value of a field.",
}


class QueryValidationError(ValueError):
    """A caller supplied an invalid table, column, operator or argument."""

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra


@dataclass
class ColumnInfo:
    name: str
    type: str
    notnull: bool
    default: Any
    primary_key: int


@dataclass
class Relationship:
    name: str
    base_table: str
    base_column: str
    target_table: str
    target_column: str
    direction: str  # "many_to_one" or "one_to_many"


@dataclass
class ComputedField:
    name: str
    function: str
    path: str
    description: str


@dataclass
class TableInfo:
    name: str
    description: str
    columns: Dict[str, ColumnInfo] = field(default_factory=dict)
    primary_key: List[str] = field(default_factory=list)
    relationships: Dict[str, Relationship] = field(default_factory=dict)
    computed_fields: Dict[str, ComputedField] = field(default_factory=dict)


@dataclass
class SchemaInfo:
    tables: Dict[str, TableInfo] = field(default_factory=dict)


def get_database_path() -> Path:
    """Resolve the configured SQLite URL to a filesystem path."""
    url = (settings.database_url or "").strip()
    if url.startswith("sqlite:////"):
        return Path("/" + url[len("sqlite:////") :]).resolve()
    if url.startswith("sqlite:///"):
        rel = url[len("sqlite:///") :]
        if rel == ":memory:":
            raise QueryValidationError(
                "The database tool requires a file-backed SQLite database"
            )
        return (BASE_DIR / rel).resolve()
    if url.startswith("file:"):
        return Path(url.split("?", 1)[0][len("file:") :]).resolve()
    return Path(url).expanduser().resolve()


def _quote_ident(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _connect_readonly(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise QueryValidationError(f"Database file not found: {path}")
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only = ON")
        con.execute("PRAGMA busy_timeout = 2000")
    except sqlite3.DatabaseError:
        con.close()
        raise
    return con


def _table_names(con: sqlite3.Connection) -> List[str]:
    rows = con.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows]


def _introspect(con: sqlite3.Connection) -> SchemaInfo:
    table_names = _table_names(con)
    schema = SchemaInfo()

    raw_columns: Dict[str, List[ColumnInfo]] = {}
    raw_fks: Dict[str, List[Tuple[str, str, str, str]]] = {}

    for table in table_names:
        quoted = _quote_ident(table)
        cols: List[ColumnInfo] = []
        for row in con.execute(f"PRAGMA table_info({quoted})").fetchall():
            # cid, name, type, notnull, dflt_value, pk
            cols.append(
                ColumnInfo(
                    name=str(row[1]),
                    type=str(row[2] or ""),
                    notnull=bool(row[3]),
                    default=row[4],
                    primary_key=int(row[5] or 0),
                )
            )
        hidden = SENSITIVE_COLUMNS.get(table, set())
        queryable = {c.name: c for c in cols if c.name not in hidden}
        raw_columns[table] = cols
        schema.tables[table] = TableInfo(
            name=table,
            description=TABLE_DESCRIPTIONS.get(table, f"Table {table}."),
            columns=queryable,
            primary_key=[
                c.name for c in sorted(
                    (c for c in cols if c.primary_key), key=lambda c: c.primary_key
                )
            ],
        )

        fk_rows = con.execute(f"PRAGMA foreign_key_list({quoted})").fetchall()
        # id, seq, table, from, to, on_update, on_delete, match
        by_id: Dict[int, List[sqlite3.Row]] = {}
        for row in fk_rows:
            by_id.setdefault(int(row[0]), []).append(row)
        fks: List[Tuple[str, str, str, str]] = []
        for fk_id in sorted(by_id):
            rows = by_id[fk_id]
            # The Persona schema uses single-column FKs.  If a composite FK is
            # ever encountered, only the first column is exposed as a relation.
            first = rows[0]
            target = str(first[2])
            from_col = str(first[3])
            to_col = str(first[4]) if first[4] is not None else ""
            fks.append((target, from_col, to_col, f"fk_{fk_id}"))
        raw_fks[table] = fks

    # Forward (many-to-one) relationships: child -> parent.
    forward_used: Dict[str, set] = {}
    reverse_candidates: Dict[str, List[Tuple[str, str, str, str]]] = {}
    for child, fks in raw_fks.items():
        if child not in schema.tables:
            continue
        for target, from_col, to_col, _fkname in fks:
            if target not in schema.tables:
                continue
            target_pk = schema.tables[target].primary_key
            if not to_col:
                to_col = target_pk[0] if target_pk else "id"
            # Only expose joins if both join columns are queryable.
            if from_col not in schema.tables[child].columns:
                continue
            if to_col not in schema.tables[target].columns:
                continue

            base_name = from_col[:-3] if from_col.endswith("_id") else from_col
            used = forward_used.setdefault(child, set())
            name = base_name or target
            if name in used:
                name = f"{base_name}_{target}"
            counter = 2
            while name in used:
                name = f"{base_name}_{target}_{counter}"
                counter += 1
            used.add(name)
            schema.tables[child].relationships[name] = Relationship(
                name=name,
                base_table=child,
                base_column=from_col,
                target_table=target,
                target_column=to_col,
                direction="many_to_one",
            )
            reverse_candidates.setdefault(target, []).append(
                (child, from_col, to_col, name)
            )

    # Reverse (one-to-many) relationships: parent -> child.
    for parent, candidates in reverse_candidates.items():
        if parent not in schema.tables:
            continue
        used = set(schema.tables[parent].relationships)
        # Count how many distinct FKs from each child point at this parent.
        per_child: Dict[str, int] = {}
        for child, _from_col, _to_col, _fwd_name in candidates:
            per_child[child] = per_child.get(child, 0) + 1
        for child, from_col, to_col, _fwd_name in candidates:
            if per_child.get(child, 0) == 1:
                base_name = child
            else:
                col_part = from_col[:-3] if from_col.endswith("_id") else from_col
                base_name = f"{child}_{col_part}"
            name = base_name
            counter = 2
            while name in used:
                name = f"{base_name}_{counter}"
                counter += 1
            used.add(name)
            schema.tables[parent].relationships[name] = Relationship(
                name=name,
                base_table=parent,
                base_column=to_col,
                target_table=child,
                target_column=from_col,
                direction="one_to_many",
            )

    # Validate and attach computed-field shortcuts.
    for table_name, defs in _COMPUTED_FIELD_DEFS.items():
        table = schema.tables.get(table_name)
        if table is None:
            continue
        for field_name, definition in defs.items():
            if field_name in table.columns:
                continue
            path = definition["path"]
            if "." not in path:
                continue
            rel_name, col = path.split(".", 1)
            rel = table.relationships.get(rel_name)
            if rel is None:
                continue
            target = schema.tables.get(rel.target_table)
            if target is None or col not in target.columns:
                continue
            table.computed_fields[field_name] = ComputedField(
                name=field_name,
                function=definition["function"],
                path=path,
                description=definition["description"],
            )

    return schema


def _schema_description(schema: SchemaInfo) -> Dict[str, Any]:
    tables_out: Dict[str, Any] = {}
    relationships_out: List[Dict[str, Any]] = []
    seen_edges = set()

    for table_name in sorted(schema.tables):
        table = schema.tables[table_name]
        columns_out: Dict[str, Any] = {}
        for col_name in table.columns:
            col = table.columns[col_name]
            columns_out[col_name] = {
                "type": col.type or "TEXT",
                "description": COLUMN_DESCRIPTIONS.get(table_name, {}).get(
                    col_name, ""
                ),
                "primary_key": bool(col.primary_key),
                "nullable": not col.notnull,
            }

        computed_out: Dict[str, Any] = {}
        for name, cf in table.computed_fields.items():
            computed_out[name] = {
                "type": "NUMBER",
                "description": cf.description,
                "formula": f"{cf.function}({cf.path})",
            }

        rels_out: Dict[str, Any] = {}
        for rel_name, rel in table.relationships.items():
            rels_out[rel_name] = {
                "to_table": rel.target_table,
                "type": rel.direction,
                "join": (
                    f"{table_name}.{rel.base_column} = "
                    f"{rel.target_table}.{rel.target_column}"
                ),
            }
            edge_key = (
                table_name,
                rel.base_column,
                rel.target_table,
                rel.target_column,
            )
            if edge_key not in seen_edges:
                seen_edges.add(edge_key)
                relationships_out.append(
                    {
                        "name": rel_name,
                        "from_table": table_name,
                        "from_column": rel.base_column,
                        "to_table": rel.target_table,
                        "to_column": rel.target_column,
                        "type": rel.direction,
                    }
                )

        tables_out[table_name] = {
            "description": table.description,
            "primary_key": table.primary_key,
            "columns": columns_out,
            "computed_fields": computed_out,
            "relationships": rels_out,
        }

    examples = [
        {
            "description": "Find songs whose artist contains 'Hayedeh', length > 180s.",
            "arguments": {
                "table": "songs",
                "filters": [
                    {"field": "artist", "op": "contains", "value": "Hayedeh"},
                    {"field": "duration", "op": ">", "value": 180},
                ],
                "sort_by": "created_at",
                "sort_order": "desc",
                "limit": 10,
            },
        },
        {
            "description": "Top-rated songs with their average rating and vote count.",
            "arguments": {
                "table": "songs",
                "fields": ["id", "title", "artist", "average_rating", "votes_count"],
                "filters": [
                    {"field": "votes_count", "op": ">=", "value": 1}
                ],
                "sort_by": "average_rating",
                "sort_order": "desc",
                "limit": 10,
            },
        },
        {
            "description": "Songs that have not received any votes yet.",
            "arguments": {
                "table": "songs",
                "fields": ["id", "title", "artist", "created_at"],
                "filters": [{"field": "votes_count", "op": "=", "value": 0}],
                "sort_by": "created_at",
                "sort_order": "desc",
                "limit": 20,
            },
        },
        {
            "description": "Songs shared by a user with a particular username.",
            "arguments": {
                "table": "songs",
                "fields": ["id", "title", "artist", "created_at"],
                "filters": [
                    {"field": "sender.username", "op": "=", "value": "pixelhs"}
                ],
                "sort_by": "created_at",
                "sort_order": "desc",
                "limit": 20,
            },
        },
        {
            "description": "Users ranked by how many songs they shared.",
            "arguments": {
                "table": "users",
                "fields": ["id", "username", "first_name", "shared_songs_count"],
                "sort_by": "shared_songs_count",
                "sort_order": "desc",
                "limit": 10,
            },
        },
        {
            "description": "Most active voters (users ranked by votes cast).",
            "arguments": {
                "table": "users",
                "fields": ["id", "username", "first_name", "votes_cast_count"],
                "sort_by": "votes_cast_count",
                "sort_order": "desc",
                "limit": 10,
            },
        },
        {
            "description": "Song counts per artist (grouped aggregation).",
            "arguments": {
                "table": "songs",
                "fields": ["artist"],
                "aggregations": [
                    {"function": "count", "field": "id", "alias": "song_count"}
                ],
                "group_by": ["artist"],
                "sort_by": "song_count",
                "sort_order": "desc",
                "limit": 10,
            },
        },
    ]

    return {
        "success": True,
        "database": "sqlite",
        "tables": tables_out,
        "relationships": relationships_out,
        "operators": [
            {"name": op, "description": _OPERATOR_DESCRIPTIONS[op]}
            for op in SUPPORTED_OPERATORS
        ],
        "aggregations": [
            {"name": fn, "description": _AGGREGATION_DESCRIPTIONS[fn]}
            for fn in SUPPORTED_AGGREGATIONS
        ],
        "logic": list(SUPPORTED_LOGIC),
        "defaults": {
            "logic": "AND",
            "sort_order": "asc",
            "limit": DEFAULT_LIMIT,
            "max_limit": MAX_LIMIT,
            "offset": 0,
        },
        "examples": examples,
        "notes": [
            "Use bare column names for the selected table, or relation.column "
            "(for example sender.username or votes.value) to auto-join a relationship.",
            "Computed fields (such as songs.average_rating and songs.votes_count) "
            "automatically join and aggregate related rows; no manual join is needed.",
            "When aggregations or computed fields are used without group_by, the "
            "selected table's primary key is grouped automatically so base columns "
            "remain meaningful.",
            "Filters default to AND; set logic to OR to match any filter. "
            "Avoid mixing aggregate filters with base-column filters under OR.",
            "Empty results are valid: success=true and count=0.",
            "This tool is read-only and cannot insert, update or delete data.",
            "Some internal identifiers are intentionally hidden from this schema.",
            "Legacy table 'pins' stores music-chart song pins, not Telegram group message pins.",
            "Group chat history is managed through search_chat_history/get_message_context; group pins through get_all_pinned_messages.",
        ],
    }


def _normalize_list(value: Any, name: str) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    raise QueryValidationError(f"'{name}' must be a list")


def _parse_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise QueryValidationError(f"'{name}' must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise QueryValidationError(f"'{name}' must be an integer") from exc
    if isinstance(value, float) and not value.is_integer():
        raise QueryValidationError(f"'{name}' must be an integer")
    return parsed


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _build_condition(expression: str, op: str, value: Any) -> Tuple[str, List[Any]]:
    if op == "is_null":
        return f"{expression} IS NULL", []
    if op == "is_not_null":
        return f"{expression} IS NOT NULL", []
    if op in {"=", "!=", ">", ">=", "<", "<="}:
        if value is None:
            raise QueryValidationError(
                f"Operator '{op}' requires a non-null value; use is_null/is_not_null"
            )
        if not _is_scalar(value):
            raise QueryValidationError(f"Operator '{op}' requires a scalar value")
        return f"{expression} {op} ?", [value]
    if op in {"contains", "starts_with", "ends_with"}:
        if value is None or not _is_scalar(value):
            raise QueryValidationError(f"Operator '{op}' requires a scalar value")
        text = _escape_like(str(value))
        if op == "contains":
            pattern = f"%{text}%"
        elif op == "starts_with":
            pattern = f"{text}%"
        else:
            pattern = f"%{text}"
        return f"CAST({expression} AS TEXT) LIKE ? ESCAPE '\\'", [pattern]
    if op in {"in", "not_in"}:
        if not isinstance(value, (list, tuple)) or not value:
            raise QueryValidationError(
                f"Operator '{op}' requires a non-empty list of values"
            )
        if not all(_is_scalar(v) for v in value):
            raise QueryValidationError(
                f"Operator '{op}' values must all be scalar"
            )
        placeholders = ", ".join("?" for _ in value)
        keyword = "IN" if op == "in" else "NOT IN"
        return f"{expression} {keyword} ({placeholders})", list(value)
    if op == "between":
        if (
            not isinstance(value, (list, tuple))
            or len(value) != 2
            or not all(_is_scalar(v) for v in value)
        ):
            raise QueryValidationError(
                "Operator 'between' requires a two-item list [low, high]"
            )
        return f"{expression} BETWEEN ? AND ?", [value[0], value[1]]
    raise QueryValidationError(
        "Unsupported filter operator",
        supported_operators=list(SUPPORTED_OPERATORS),
    )


def _run_filter_query(
    db_path: Path,
    *,
    table: str,
    filters: Any = None,
    logic: Any = "AND",
    fields: Any = None,
    joins: Any = None,
    aggregations: Any = None,
    group_by: Any = None,
    sort_by: Any = None,
    sort_order: Any = None,
    limit: Any = None,
    offset: Any = None,
) -> Dict[str, Any]:
    if not isinstance(table, str) or not table.strip():
        raise QueryValidationError("'table' is required and must be a string")
    table = table.strip()

    logic_value = "AND" if logic is None else str(logic).strip().upper()
    if logic_value not in SUPPORTED_LOGIC:
        raise QueryValidationError(
            "'logic' must be AND or OR", supported_logic=list(SUPPORTED_LOGIC)
        )

    # Validate size arguments before opening the database so errors are fast.
    try:
        limit_value = DEFAULT_LIMIT if limit is None else _parse_int(limit, "limit")
    except QueryValidationError:
        raise
    if limit_value < 1:
        raise QueryValidationError("'limit' must be at least 1")
    if limit_value > MAX_LIMIT:
        limit_value = MAX_LIMIT

    offset_value = 0 if offset is None else _parse_int(offset, "offset")
    if offset_value < 0:
        raise QueryValidationError("'offset' must be 0 or greater")

    if sort_order is None:
        sort_order_value = "asc"
    else:
        sort_order_value = str(sort_order).strip().lower()
    if sort_order_value not in {"asc", "desc"}:
        raise QueryValidationError("'sort_order' must be 'asc' or 'desc'")

    filters_list = _normalize_list(filters, "filters")
    joins_list = _normalize_list(joins, "joins")
    aggs_list = _normalize_list(aggregations, "aggregations")
    group_by_list = _normalize_list(group_by, "group_by")

    fields_list: Optional[List[str]]
    if fields is None:
        fields_list = None
    else:
        raw_fields = _normalize_list(fields, "fields")
        fields_list = []
        for raw in raw_fields:
            if not isinstance(raw, str) or not raw.strip():
                raise QueryValidationError("'fields' entries must be non-empty strings")
            cleaned = raw.strip()
            if cleaned not in fields_list:
                fields_list.append(cleaned)

    con = _connect_readonly(db_path)
    try:
        schema = _introspect(con)
        if table not in schema.tables:
            raise QueryValidationError(
                f"Unknown table '{table}'",
                available_tables=sorted(schema.tables),
            )
        table_info = schema.tables[table]

        # ---------- relationships / joins ----------
        join_aliases: Dict[str, str] = {}
        join_order: List[Relationship] = []

        def resolve_relationship(prefix: str) -> Relationship:
            if prefix in table_info.relationships:
                return table_info.relationships[prefix]
            # Allow the target table name when that relationship is unambiguous.
            matches = [
                rel
                for rel in table_info.relationships.values()
                if rel.target_table == prefix
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise QueryValidationError(
                    f"Relationship prefix '{prefix}' is ambiguous; use one of: "
                    + ", ".join(rel.name for rel in matches),
                    available_relationships=sorted(table_info.relationships),
                )
            raise QueryValidationError(
                f"Unknown relationship '{prefix}' for table '{table}'",
                available_relationships=sorted(table_info.relationships),
            )

        def add_join(rel: Relationship) -> str:
            if rel.name not in join_aliases:
                alias = f"j{len(join_order)}"
                join_aliases[rel.name] = alias
                join_order.append(rel)
            return join_aliases[rel.name]

        for raw_join in joins_list:
            if isinstance(raw_join, dict):
                raw_join = raw_join.get("relationship") or raw_join.get("name")
            if not isinstance(raw_join, str) or not raw_join.strip():
                raise QueryValidationError(
                    "'joins' entries must be relationship names"
                )
            add_join(resolve_relationship(raw_join.strip()))

        def resolve_data_field(ref: str) -> Tuple[str, str, Optional[str]]:
            """Return (sql_expression, column_name, optional_relation_name)."""
            if not isinstance(ref, str) or not ref.strip():
                raise QueryValidationError("Field names must be non-empty strings")
            ref = ref.strip()
            if "." in ref:
                prefix, col = ref.split(".", 1)
                prefix = prefix.strip()
                col = col.strip()
                if prefix == table:
                    if col not in table_info.columns:
                        raise QueryValidationError(
                            f"Unknown column '{col}' on table '{table}'",
                            available_columns=sorted(table_info.columns),
                        )
                    return f'b.{_quote_ident(col)}', col, None
                if not _IDENTIFIER_RE.match(col):
                    raise QueryValidationError(f"Invalid column name '{col}'")
                rel = resolve_relationship(prefix)
                target = schema.tables[rel.target_table]
                if col not in target.columns:
                    raise QueryValidationError(
                        f"Unknown column '{col}' on related table '{rel.target_table}'",
                        available_columns=sorted(target.columns),
                    )
                alias = add_join(rel)
                return f'{alias}.{_quote_ident(col)}', col, rel.name

            if ref in table_info.columns:
                return f'b.{_quote_ident(ref)}', ref, None
            # Convenience for weak LLMs: when exactly one explicitly joined
            # relationship has this column, use it without requiring a prefix.
            joined_matches = []
            for rel in join_order:
                target_cols = schema.tables[rel.target_table].columns
                if ref in target_cols:
                    joined_matches.append(rel)
            if len(joined_matches) == 1:
                rel = joined_matches[0]
                alias = join_aliases[rel.name]
                return f'{alias}.{_quote_ident(ref)}', ref, rel.name
            raise QueryValidationError(
                f"Unknown column '{ref}' on table '{table}'",
                available_columns=sorted(table_info.columns),
                available_computed_fields=sorted(table_info.computed_fields),
            )

        # ---------- aggregations & computed fields ----------
        # alias -> SQL aggregate expression
        aggregate_exprs: Dict[str, str] = {}
        aggregate_order: List[str] = []
        # computed fields are correlated scalar subqueries so multiple ones can
        # be selected/filtered without multiplying rows (no join cross-product).
        computed_exprs: Dict[str, str] = {}
        computed_order: List[str] = []

        def add_aggregate(alias: str, expression: str) -> None:
            if alias in table_info.columns:
                raise QueryValidationError(
                    f"Aggregation alias '{alias}' conflicts with a column name"
                )
            if alias in aggregate_exprs or alias in computed_exprs:
                raise QueryValidationError(
                    f"Duplicate or conflicting field alias '{alias}'"
                )
            if not _IDENTIFIER_RE.match(alias):
                raise QueryValidationError(
                    f"Invalid aggregation alias '{alias}'; use letters, digits and underscores"
                )
            aggregate_exprs[alias] = expression
            aggregate_order.append(alias)

        def ensure_computed_field(name: str) -> None:
            if name in computed_exprs:
                return
            if name in aggregate_exprs:
                return
            cf = table_info.computed_fields.get(name)
            if cf is None:
                raise QueryValidationError(
                    f"Unknown computed field '{name}' on table '{table}'",
                    available_computed_fields=sorted(table_info.computed_fields),
                )
            prefix, col = cf.path.split(".", 1)
            rel = resolve_relationship(prefix)
            target = schema.tables[rel.target_table]
            if col not in target.columns:
                raise QueryValidationError(
                    f"Computed field '{name}' references a missing column"
                )
            sub_alias = f"c{len(computed_order)}"
            where_expr = (
                f'{sub_alias}.{_quote_ident(rel.target_column)} = '
                f'b.{_quote_ident(rel.base_column)}'
            )
            value_expr = f'{sub_alias}.{_quote_ident(col)}'
            if cf.function == "count":
                # Counting the joined column yields 0 for no related rows.
                subquery = (
                    f'(SELECT COUNT({value_expr}) FROM '
                    f'{_quote_ident(rel.target_table)} AS {sub_alias} '
                    f'WHERE {where_expr})'
                )
            else:
                subquery = (
                    f'(SELECT {cf.function.upper()}({value_expr}) FROM '
                    f'{_quote_ident(rel.target_table)} AS {sub_alias} '
                    f'WHERE {where_expr})'
                )
            computed_exprs[name] = subquery
            computed_order.append(name)

        for idx, raw_agg in enumerate(aggs_list):
            if not isinstance(raw_agg, dict):
                raise QueryValidationError(
                    f"aggregations[{idx}] must be an object with function and field"
                )
            fn = str(raw_agg.get("function") or "").strip().lower()
            if fn not in SUPPORTED_AGGREGATIONS:
                raise QueryValidationError(
                    f"Unsupported aggregation function '{fn}'",
                    supported_aggregations=list(SUPPORTED_AGGREGATIONS),
                )
            source = raw_agg.get("field")
            if not isinstance(source, str) or not source.strip():
                raise QueryValidationError(
                    f"aggregations[{idx}] requires a 'field' (use '*' for count(*))"
                )
            source = source.strip()
            alias = raw_agg.get("alias")
            if alias is None:
                generated = re.sub(r"[^A-Za-z0-9_]+", "_", source).strip("_")
                alias = f"{fn}_{generated or 'all'}"
            if not isinstance(alias, str) or not alias.strip():
                raise QueryValidationError(
                    f"aggregations[{idx}] alias must be a non-empty string"
                )
            alias = alias.strip()
            if source == "*":
                if fn != "count":
                    raise QueryValidationError(
                        "Only count aggregation supports field '*'"
                    )
                add_aggregate(alias, "COUNT(*)")
            else:
                expr, _col, _rel = resolve_data_field(source)
                add_aggregate(alias, f"{fn.upper()}({expr})")

        # ---------- output fields ----------
        selected: List[Tuple[str, str]] = []  # (result key, SQL expression)
        used_keys: set = set()

        def add_selected(key: str, expression: str) -> None:
            if key in used_keys:
                return
            used_keys.add(key)
            selected.append((key, expression))

        if fields_list is None:
            for col_name in table_info.columns:
                add_selected(col_name, f'b.{_quote_ident(col_name)}')
        else:
            for ref in fields_list:
                if ref in aggregate_exprs:
                    add_selected(ref, aggregate_exprs[ref])
                elif ref in table_info.computed_fields:
                    ensure_computed_field(ref)
                    add_selected(ref, computed_exprs[ref])
                elif ref in computed_exprs:
                    add_selected(ref, computed_exprs[ref])
                else:
                    expr, col, rel_name = resolve_data_field(ref)
                    key = col
                    if key in used_keys:
                        key = f"{rel_name}_{col}" if rel_name else ref
                    add_selected(key, expr)

        # Explicit aggregations and computed fields used by filters/sorting are
        # always useful in the output; include them after requested fields.
        def ensure_aggregate_selected(alias: str) -> None:
            if alias in used_keys:
                return
            add_selected(alias, aggregate_exprs[alias])

        def ensure_computed_selected(alias: str) -> None:
            if alias in used_keys:
                return
            add_selected(alias, computed_exprs[alias])

        # ---------- filters ----------
        base_conditions: List[str] = []
        aggregate_conditions: List[str] = []
        base_params: List[Any] = []
        aggregate_params: List[Any] = []

        for idx, raw_filter in enumerate(filters_list):
            if not isinstance(raw_filter, dict):
                raise QueryValidationError(
                    f"filters[{idx}] must be an object with field, op and value"
                )
            field_ref = raw_filter.get("field")
            if not isinstance(field_ref, str) or not field_ref.strip():
                raise QueryValidationError(
                    f"filters[{idx}].field must be a non-empty string"
                )
            field_ref = field_ref.strip()
            op_raw = raw_filter.get("op", "=")
            if not isinstance(op_raw, str) or not op_raw.strip():
                raise QueryValidationError(
                    f"filters[{idx}].op must be a non-empty string"
                )
            op = op_raw.strip()
            if op not in SUPPORTED_OPERATORS:
                op_lower = op.lower()
                if op_lower in SUPPORTED_OPERATORS:
                    op = op_lower
                else:
                    # Add the helpful supported_operators list on every
                    # unsupported operator error.
                    raise QueryValidationError(
                        "Unsupported filter operator",
                        supported_operators=list(SUPPORTED_OPERATORS),
                    )
            value = raw_filter.get("value")

            if field_ref in aggregate_exprs:
                expr = aggregate_exprs[field_ref]
                is_aggregate = True
            elif field_ref in table_info.computed_fields:
                ensure_computed_field(field_ref)
                expr = computed_exprs[field_ref]
                is_aggregate = False
            elif field_ref in computed_exprs:
                expr = computed_exprs[field_ref]
                is_aggregate = False
            else:
                expr, _col, _rel = resolve_data_field(field_ref)
                is_aggregate = False

            condition, params = _build_condition(expr, op, value)
            if is_aggregate:
                aggregate_conditions.append(condition)
                aggregate_params.extend(params)
            else:
                base_conditions.append(condition)
                base_params.extend(params)

        if (
            logic_value == "OR"
            and base_conditions
            and aggregate_conditions
        ):
            raise QueryValidationError(
                "Cannot combine aggregate/computed-field filters with base-column "
                "filters using OR; use AND or split the query"
            )

        # ---------- sorting ----------
        if sort_by is None:
            if table_info.primary_key:
                sort_expr = f'b.{_quote_ident(table_info.primary_key[0])}'
            elif table_info.columns:
                sort_expr = f'b.{_quote_ident(next(iter(table_info.columns)))}'
            else:
                raise QueryValidationError(f"Table '{table}' has no queryable columns")
        else:
            if not isinstance(sort_by, str) or not sort_by.strip():
                raise QueryValidationError("'sort_by' must be a non-empty field name")
            sort_ref = sort_by.strip()
            if sort_ref in aggregate_exprs:
                sort_expr = aggregate_exprs[sort_ref]
            elif sort_ref in table_info.computed_fields:
                ensure_computed_field(sort_ref)
                sort_expr = computed_exprs[sort_ref]
            elif sort_ref in computed_exprs:
                sort_expr = computed_exprs[sort_ref]
            else:
                sort_expr, _col, _rel = resolve_data_field(sort_ref)

        # ---------- grouping ----------
        group_sql: List[str] = []
        for ref in group_by_list:
            if not isinstance(ref, str) or not ref.strip():
                raise QueryValidationError(
                    "'group_by' entries must be non-empty field names"
                )
            ref = ref.strip()
            if ref in aggregate_exprs:
                raise QueryValidationError(
                    f"Cannot group by aggregate field '{ref}'"
                )
            expr, _col, _rel = resolve_data_field(ref)
            if expr not in group_sql:
                group_sql.append(expr)

        if aggregate_exprs and not group_sql:
            if not table_info.primary_key:
                raise QueryValidationError(
                    f"Table '{table}' has no primary key; supply group_by when aggregating"
                )
            group_sql = [
                f'b.{_quote_ident(col)}' for col in table_info.primary_key
            ]

        # Include every aggregate that was explicitly requested or implicitly
        # added through a filter/sort, so callers see the value they queried.
        for alias in aggregate_order:
            ensure_aggregate_selected(alias)
        for alias in computed_order:
            ensure_computed_selected(alias)

        # ---------- assemble SQL ----------
        select_sql = ", ".join(
            f"{expr} AS {_quote_ident(key)}" for key, expr in selected
        )
        from_sql = f"{_quote_ident(table)} AS b"
        join_sql_parts: List[str] = []
        for rel in join_order:
            alias = join_aliases[rel.name]
            join_sql_parts.append(
                f"LEFT JOIN {_quote_ident(rel.target_table)} AS {alias} "
                f"ON b.{_quote_ident(rel.base_column)} = "
                f"{alias}.{_quote_ident(rel.target_column)}"
            )

        where_sql = ""
        if base_conditions:
            joiner = f" {logic_value} "
            where_sql = " WHERE " + joiner.join(f"({c})" for c in base_conditions)

        group_sql_part = ""
        if group_sql:
            group_sql_part = " GROUP BY " + ", ".join(group_sql)

        having_sql = ""
        if aggregate_conditions:
            # When base conditions also exist and logic is AND, both groups
            # apply.  (OR with mixed groups was rejected above.)
            joiner = f" {logic_value} "
            having_sql = " HAVING " + joiner.join(
                f"({c})" for c in aggregate_conditions
            )

        order_sql = (
            f" ORDER BY {sort_expr} "
            f"{'DESC' if sort_order_value == 'desc' else 'ASC'}"
        )
        limit_sql = " LIMIT ? OFFSET ?"

        sql = (
            f"SELECT {select_sql} FROM {from_sql}"
            + (" " + " ".join(join_sql_parts) if join_sql_parts else "")
            + where_sql
            + group_sql_part
            + having_sql
            + order_sql
            + limit_sql
        )
        params = base_params + aggregate_params + [limit_value + 1, offset_value]

        deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1000
            if steps > MAX_SQL_VM_STEPS or time.monotonic() > deadline:
                return 1
            return 0

        con.set_progress_handler(progress, 1000)
        try:
            rows = con.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc).lower():
                return {
                    "success": False,
                    "error": "Query timed out or exceeded the complexity limit",
                }
            raise QueryValidationError(f"Query failed: {exc}") from exc
        finally:
            con.set_progress_handler(None, 0)

        has_more = len(rows) > limit_value
        rows = rows[:limit_value]
        keys = [key for key, _expr in selected]
        results: List[Dict[str, Any]] = []
        for row in rows:
            item: Dict[str, Any] = {}
            for key in keys:
                value = row[key]
                if isinstance(value, float):
                    value = round(value, 4)
                elif isinstance(value, (bytes, bytearray, memoryview)):
                    value = bytes(value).decode("utf-8", errors="replace")
                item[key] = value
            results.append(item)

        return {
            "success": True,
            "table": table,
            "count": len(results),
            "results": results,
            "has_more": has_more,
        }
    finally:
        con.close()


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
    **extra: Any,
) -> Dict[str, Any]:
    """Query and filter the configured read-only SQLite database.

    See ``database_tools.definitions.FILTER_DATABASE_DESCRIPTION`` for the
    complete LLM-facing contract.  Never accepts raw SQL.
    """
    if extra:
        return {
            "success": False,
            "error": f"Unsupported argument(s): {', '.join(sorted(extra))}",
        }
    try:
        return _run_filter_query(
            get_database_path(),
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
    except QueryValidationError as exc:
        result: Dict[str, Any] = {"success": False, "error": exc.message}
        result.update(exc.extra)
        return result
    except sqlite3.Error:
        return {"success": False, "error": "Database query failed"}


def get_database_schema() -> Dict[str, Any]:
    """Return the compact, LLM-friendly schema description for the database."""
    try:
        con = _connect_readonly(get_database_path())
        try:
            schema = _introspect(con)
        finally:
            con.close()
        return _schema_description(schema)
    except QueryValidationError as exc:
        result: Dict[str, Any] = {"success": False, "error": exc.message}
        result.update(exc.extra)
        return result
    except sqlite3.Error:
        return {"success": False, "error": "Database schema inspection failed"}


class DatabaseQueryEngine:
    """Convenience wrapper bound to an explicit SQLite path (useful for tests)."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()

    def get_schema(self) -> Dict[str, Any]:
        try:
            con = _connect_readonly(self.db_path)
            try:
                schema = _introspect(con)
            finally:
                con.close()
            return _schema_description(schema)
        except QueryValidationError as exc:
            result: Dict[str, Any] = {"success": False, "error": exc.message}
            result.update(exc.extra)
            return result
        except sqlite3.Error:
            return {"success": False, "error": "Database schema inspection failed"}

    def filter(self, **kwargs: Any) -> Dict[str, Any]:
        allowed = {
            "table", "filters", "logic", "fields", "joins", "aggregations",
            "group_by", "sort_by", "sort_order", "limit", "offset",
        }
        unknown = sorted(set(kwargs) - allowed)
        if unknown:
            return {
                "success": False,
                "error": f"Unsupported argument(s): {', '.join(unknown)}",
            }
        try:
            return _run_filter_query(self.db_path, **kwargs)
        except QueryValidationError as exc:
            result: Dict[str, Any] = {"success": False, "error": exc.message}
            result.update(exc.extra)
            return result
        except sqlite3.Error:
            return {"success": False, "error": "Database query failed"}
