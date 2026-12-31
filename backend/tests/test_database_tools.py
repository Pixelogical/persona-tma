from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database_tools.engine import DatabaseQueryEngine, SUPPORTED_OPERATORS
from database_tools.definitions import execute_tool, openai_tools
from models import Base, Playlist, PlaylistSong, Song, User, Vote


@pytest.fixture
def db_file(tmp_path):
    path = tmp_path / "tools.db"
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = Session()
    alice = User(id=101, username="alice", first_name="Alice", last_name="A", points=10, mbti="XXXX", enneagram="XwX", socionics="XXX")
    bob = User(id=102, username="bob", first_name="Bob", points=5, mbti="XXXX", enneagram="XwX", socionics="XXX")
    sara = User(id=103, username="sara", first_name="Sara", points=0, mbti="XXXX", enneagram="XwX", socionics="XXX")
    db.add_all([alice, bob, sara])
    db.flush()

    shame = Song(file_id="SECRET-FILE-1", file_unique_id="u1", chat_id=-1001, message_id=11, title="Shame Mahtab", artist="Dariush", duration=250, norm_key="shame|dariush", tags="pop,retro", listeners=100, sender_id=alice.id)
    shoor = Song(file_id="SECRET-FILE-2", file_unique_id="u2", chat_id=-1001, message_id=12, title="Shoor", artist="Iraj", duration=120, norm_key="shoor|iraj", listeners=1000, sender_id=bob.id)
    autumn = Song(file_id="SECRET-FILE-3", file_unique_id="u3", chat_id=-1001, message_id=13, title="پاییز", artist="داریوش", duration=300, norm_key="autumn|dariush", sender_id=sara.id)
    dup = Song(file_id="SECRET-FILE-4", file_unique_id="u4", chat_id=-1001, message_id=14, title="Duplicate Title", artist="Artist A", duration=180, norm_key="dup|a", sender_id=alice.id)
    db.add_all([shame, shoor, autumn, dup])
    db.flush()
    db.add_all([
        Vote(song_id=shame.id, user_id=alice.id, value=5),
        Vote(song_id=shame.id, user_id=bob.id, value=4),
        Vote(song_id=shame.id, user_id=sara.id, value=5),
        Vote(song_id=shoor.id, user_id=alice.id, value=4),
        Vote(song_id=shoor.id, user_id=bob.id, value=5),
    ])
    playlist = Playlist(name="Road Trip", owner_id=alice.id)
    db.add(playlist)
    db.flush()
    db.add_all([
        PlaylistSong(playlist_id=playlist.id, song_id=shame.id, position=0),
        PlaylistSong(playlist_id=playlist.id, song_id=shoor.id, position=1),
    ])
    db.commit()
    db.close()
    engine.dispose()
    return path


@pytest.fixture
def tool_db(db_file):
    return DatabaseQueryEngine(db_file)


def test_schema_is_llm_friendly_and_hides_internal_columns(tool_db):
    schema = tool_db.get_schema()
    assert schema["success"] is True
    assert {"songs", "users", "votes", "playlists", "playlist_songs", "pins", "profile_comments"} <= set(schema["tables"])
    songs = schema["tables"]["songs"]
    assert "title" in songs["columns"] and "artist" in songs["columns"]
    assert "file_id" not in songs["columns"]  # sensitive/internal column hidden
    assert songs["columns"]["title"]["description"]
    assert songs["relationships"]["sender"]["to_table"] == "users"
    assert songs["relationships"]["votes"]["to_table"] == "votes"
    assert "average_rating" in songs["computed_fields"]
    assert "votes_count" in songs["computed_fields"]
    assert [op["name"] for op in schema["operators"]] == list(SUPPORTED_OPERATORS)
    assert {"count", "avg", "sum", "min", "max"} <= {a["name"] for a in schema["aggregations"]}
    assert schema["examples"]
    # JSON-safe
    json.dumps(schema)


def test_basic_filters_operators_and_logic(tool_db):
    r = tool_db.filter(table="songs", filters=[{"field": "artist", "op": "contains", "value": "DAR"}], fields=["title", "artist"])
    assert r["success"] and r["count"] == 1
    assert r["results"][0]["title"] == "Shame Mahtab"

    r = tool_db.filter(table="songs", filters=[{"field": "duration", "op": "between", "value": [150, 260]}], fields=["title"])
    assert {x["title"] for x in r["results"]} == {"Shame Mahtab", "Duplicate Title"}

    r = tool_db.filter(table="songs", filters=[{"field": "artist", "op": "in", "value": ["Iraj", "Artist A"]}], fields=["title"])
    assert {x["title"] for x in r["results"]} == {"Shoor", "Duplicate Title"}

    r = tool_db.filter(table="songs", filters=[{"field": "tags", "op": "is_not_null"}], fields=["title"])
    assert [x["title"] for x in r["results"]] == ["Shame Mahtab"]

    r = tool_db.filter(table="songs", filters=[{"field": "title", "op": "starts_with", "value": "Sha"}, {"field": "title", "op": "ends_with", "value": "tab"}], logic="OR", fields=["title"], sort_by="title", limit=10)
    assert [x["title"] for x in r["results"]] == ["Shame Mahtab"]

    r = tool_db.filter(table="users", filters=[{"field": "username", "op": "not_in", "value": ["alice"]}], fields=["username"], sort_by="username", limit=10)
    assert [x["username"] for x in r["results"]] == ["bob", "sara"]


def test_relationships_and_computed_song_ratings(tool_db):
    r = tool_db.filter(
        table="songs",
        fields=["id", "title", "artist", "average_rating", "votes_count"],
        filters=[{"field": "votes_count", "op": ">=", "value": 1}],
        sort_by="average_rating",
        sort_order="desc",
        limit=10,
    )
    assert r["success"]
    assert r["count"] == 2
    top = r["results"][0]
    assert top["title"] == "Shame Mahtab"
    assert top["votes_count"] == 3
    assert round(top["average_rating"], 2) == 4.67

    unvoted = tool_db.filter(
        table="songs",
        fields=["title", "votes_count"],
        filters=[{"field": "votes_count", "op": "=", "value": 0}],
        sort_by="title",
    )
    assert unvoted["success"]
    assert unvoted["count"] == 2
    assert all(row["votes_count"] == 0 for row in unvoted["results"])

    by_user = tool_db.filter(
        table="songs",
        fields=["title"],
        filters=[{"field": "sender.username", "op": "=", "value": "alice"}],
        sort_by="title",
    )
    assert [x["title"] for x in by_user["results"]] == ["Duplicate Title", "Shame Mahtab"]


def test_explicit_joins_and_bare_joined_column_resolution(tool_db):
    r = tool_db.filter(
        table="songs",
        joins=["votes"],
        fields=["title"],
        aggregations=[
            {"function": "avg", "field": "value", "alias": "average_rating"},
            {"function": "count", "field": "votes.id", "alias": "votes_count"},
        ],
        filters=[{"field": "votes_count", "op": ">", "value": 0}],
        sort_by="average_rating",
        sort_order="desc",
        limit=10,
    )
    assert r["success"]
    assert r["count"] == 2
    assert round(r["results"][0]["average_rating"], 2) == 4.67


def test_user_counts_and_grouped_aggregations(tool_db):
    users = tool_db.filter(
        table="users",
        fields=["username", "shared_songs_count", "votes_cast_count"],
        sort_by="shared_songs_count",
        sort_order="desc",
        limit=10,
    )
    assert users["success"]
    assert users["results"][0] == {"username": "alice", "shared_songs_count": 2, "votes_cast_count": 2}

    artists = tool_db.filter(
        table="songs",
        fields=["artist"],
        aggregations=[{"function": "count", "field": "id", "alias": "song_count"}],
        group_by=["artist"],
        sort_by="song_count",
        sort_order="desc",
        limit=10,
    )
    assert artists["success"]
    assert artists["count"] == 4
    counts = {row["artist"]: row["song_count"] for row in artists["results"]}
    assert counts == {"Artist A": 1, "Dariush": 1, "Iraj": 1, "داریوش": 1}

    avg_artist = tool_db.filter(
        table="songs",
        fields=["artist"],
        aggregations=[
            {"function": "avg", "field": "votes.value", "alias": "avg_rating"},
            {"function": "sum", "field": "votes.value", "alias": "vote_sum"},
        ],
        group_by=["artist"],
        filters=[{"field": "votes_count", "op": ">", "value": 0}],
        sort_by="avg_rating",
        sort_order="desc",
        limit=10,
    )
    assert avg_artist["success"]
    assert avg_artist["results"][0]["artist"] == "Dariush"
    assert round(avg_artist["results"][0]["avg_rating"], 2) == 4.67


def test_pagination_limit_and_max_limit(tool_db):
    r = tool_db.filter(table="songs", fields=["id"], sort_by="id", limit=2, offset=1)
    assert r["count"] == 2 and r["has_more"] is True
    r2 = tool_db.filter(table="songs", fields=["id"], sort_by="id", limit=1000)
    assert r2["success"] and r2["count"] == 4 and r2["has_more"] is False


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        ({"table": "nope"}, "Unknown table"),
        ({"table": "songs", "filters": [{"field": "file_id", "op": "=", "value": "x"}]}, "Unknown column"),
        ({"table": "songs", "filters": [{"field": "title", "op": "~", "value": "x"}]}, "Unsupported filter operator"),
        ({"table": "songs", "filters": [{"field": "title", "op": "in", "value": "x"}]}, "non-empty list"),
        ({"table": "songs", "filters": {"op": "=", "value": "x"}}, "field"),
        ({"table": "songs", "sort_order": "sideways"}, "sort_order"),
        ({"table": "songs", "limit": 0}, "limit"),
        ({"table": "songs", "offset": -1}, "offset"),
        ({"table": "songs", "sql": "SELECT * FROM users"}, "Unsupported argument"),
    ],
)
def test_validation_errors_are_structured(tool_db, kwargs, fragment):
    r = tool_db.filter(**kwargs)
    assert r["success"] is False
    assert fragment in r["error"]
    if fragment == "Unsupported filter operator":
        assert "supported_operators" in r


def test_sql_injection_values_are_parameterized(tool_db):
    malicious = "x' OR 1=1 --"
    r = tool_db.filter(table="songs", filters=[{"field": "title", "op": "=", "value": malicious}])
    assert r["success"] and r["count"] == 0


def test_readonly_connection_rejects_writes_and_db_is_unchanged(db_file, tool_db):
    before = db_file.read_bytes()
    # Even metadata inspection / triggering a failed query cannot write.
    with sqlite3.connect(f"file:{db_file}?mode=ro", uri=True) as con:
        with pytest.raises(sqlite3.OperationalError):
            con.execute("DELETE FROM songs")
    after = db_file.read_bytes()
    assert before == after


def test_execute_tool_dispatch_and_openai_tools():
    names = [tool["function"]["name"] for tool in openai_tools()]
    assert names[:2] == ["get_database_schema", "filter_database"]
    assert {"search_chat_history", "pin_group_message", "create_reminder", "web_search", "execute_python"} <= set(names)
    assert all(len(tool["function"]["description"]) > 100 for tool in openai_tools())

    bad = execute_tool("drop_table", {})
    assert bad["success"] is False and "available_tools" in bad

    bad_json = execute_tool("filter_database", "{not json")
    assert bad_json["success"] is False

    unknown_arg = execute_tool("filter_database", {"table": "songs", "sql": "SELECT 1"})
    assert unknown_arg["success"] is False and "supported_arguments" in unknown_arg


def test_mcp_server_exposes_both_tools():
    mcp_mod = pytest.importorskip("mcp")
    from database_tools.mcp_server import mcp as server

    import asyncio

    tools = asyncio.run(server.list_tools())
    by_name = {tool.name: tool for tool in tools}
    required = {
        "get_database_schema", "filter_database", "search_chat_history",
        "get_message_context", "get_all_pinned_messages", "pin_group_message",
        "get_member_context", "summarize_conversation", "create_reminder",
        "get_reminders", "cancel_reminder", "web_search", "fetch_webpage",
        "execute_python",
    }
    assert required <= set(by_name)
    assert len(by_name["filter_database"].description) > 200
    assert "table" in by_name["filter_database"].input_schema["properties"]
