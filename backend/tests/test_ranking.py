from __future__ import annotations

from datetime import datetime

import pytest

from assistant_tools import ranking
from assistant_tools.ranking import (
    rank_members_by_song_taste,
    rank_most_active_members,
    rank_songs_weighted,
)
from assistant_tools.registry import execute_assistant_tool_sync, tool_names
from bot.group_commands.render import render_markdown
from models import Song, User, Vote


def _song(db, uid, title, created_at, sender_id):
    song = Song(
        file_id=f"file-{uid}",
        file_unique_id=f"unique-{uid}",
        chat_id=-1001,
        message_id=uid,
        title=title,
        artist="Artist",
        duration=100,
        norm_key=f"{title}|artist",
        sender_id=sender_id,
        created_at=created_at,
    )
    db.add(song)
    db.flush()
    return song


def _votes(db, song, values):
    for index, value in enumerate(values):
        user = User(id=song.id * 100 + index + 1, first_name="V", points=0)
        db.add(user)
        db.flush()
        db.add(Vote(song_id=song.id, user_id=user.id, value=value))


@pytest.fixture
def ranked_db(db, monkeypatch):
    monkeypatch.setattr(ranking, "SessionLocal", lambda: db)
    old = datetime(2025, 6, 1)
    new = datetime(2026, 6, 1)
    sender = User(id=900000, first_name="S", points=0)
    db.add(sender)
    db.flush()
    a = _song(db, 1, "A", new, sender.id)
    b = _song(db, 2, "B", new, sender.id)
    c = _song(db, 3, "C", new, sender.id)
    d = _song(db, 4, "D", old, sender.id)
    unvoted = _song(db, 5, "E", new, sender.id)
    _votes(db, a, [5, 5, 5])
    _votes(db, b, [5])
    _votes(db, c, [3] * 10)
    _votes(db, d, [1, 1])
    db.commit()
    return db


def test_weighted_ranking_formula_year_filter_and_unvoted_exclusion(ranked_db):
    result = rank_songs_weighted(year=2026, limit=10)
    assert result["success"] is True
    # Mean of all rated songs' averages: (5 + 5 + 3 + 1) / 4.
    assert result["global_average_rating"] == pytest.approx(3.5)
    assert result["total_rated_songs"] == 4
    rows = result["results"]
    assert [row["title"] for row in rows] == ["A", "B", "C"]
    assert [row["rank"] for row in rows] == [1, 2, 3]
    assert rows[0]["votes"] == 3 and rows[0]["average_rating"] == 5.0
    assert rows[0]["link"] == "https://t.me/c/1001/1"
    assert rows[0]["sender_name"] == "S"
    assert rows[0]["score"] == pytest.approx((3 / 13) * 5 + (10 / 13) * 3.5, abs=1e-5)
    assert rows[1]["score"] == pytest.approx((1 / 11) * 5 + (10 / 11) * 3.5, abs=1e-5)
    assert rows[2]["score"] == pytest.approx((10 / 20) * 3 + (10 / 20) * 3.5, abs=1e-5)
    assert all(row["title"] != "E" for row in rows)


def test_weighted_ranking_min_votes_limit_and_tie_sort(ranked_db):
    filtered = rank_songs_weighted(year=2026, min_votes=2, limit=1)
    assert filtered["success"] is True
    assert [row["title"] for row in filtered["results"]] == ["A"]
    assert filtered["matched_count"] == 2


def test_weighted_ranking_validation_and_tool_registration(ranked_db):
    bad = rank_songs_weighted(year="not-a-year")
    assert bad["success"] is False
    assert "year" in bad["error"]
    assert "rank_songs_weighted" in tool_names()
    dispatched = execute_assistant_tool_sync(
        "rank_songs_weighted", {"year": 2026, "limit": 3}
    )
    assert dispatched["success"] is True
    assert dispatched["results"][0]["title"] == "A"


def test_member_taste_ranking_returns_mention_and_top_song_links(ranked_db):
    result = rank_members_by_song_taste(
        year=2026, min_votes=3, limit=3, top_songs=2
    )
    assert result["success"] is True
    top = result["results"][0]
    assert top["user_id"] == 900000
    assert top["name"] == "S"
    assert top["mention_url"] == "tg://user?id=900000"
    assert top["votes"] == 14
    assert top["songs_count"] == 4  # A, B, C and unvoted E in 2026 (D is 2025)
    assert top["rated_songs_count"] == 3
    # Equal weight per rated song: (5 + 5 + 3) / 3, not pooled votes (55/14).
    assert top["average_rating"] == pytest.approx(13 / 3, abs=1e-4)
    assert top["score"] == pytest.approx(
        (14 / 24) * (13 / 3) + (10 / 24) * 3.5, abs=1e-5
    )
    assert [song["title"] for song in top["top_songs"]] == ["A", "B"]

    default_threshold = rank_members_by_song_taste(year=2026, top_songs=0)
    assert default_threshold["filters"]["minimum_votes"] == 10
    assert len(default_threshold["results"]) == 1
    excluded = rank_members_by_song_taste(
        year=2026, minimum_votes=15, top_songs=0
    )
    assert excluded["results"] == []
    assert top["top_songs"][0]["link"] == "https://t.me/c/1001/1"


def test_member_top_rated_songs_mode_and_most_active_ranking(ranked_db):
    top_mode = rank_members_by_song_taste(
        year=2026,
        top_rated_songs=2,
        minimum_rated_songs=2,
        minimum_votes=0,
        prior_votes=10,
        top_songs=0,
    )
    assert top_mode["success"] is True
    member = top_mode["results"][0]
    score_a = (3 / 13) * 5 + (10 / 13) * 3.5
    score_b = (1 / 11) * 5 + (10 / 11) * 3.5
    assert member["score"] == pytest.approx((score_a + score_b) / 2, abs=1e-5)
    assert member["scoring_songs_count"] == 2
    assert member["rated_songs_count"] == 3

    active = rank_most_active_members(year=2026, limit=3)
    assert active["success"] is True
    assert active["results"][0]["songs_count"] == 4
    assert active["results"][0]["mention_url"] == "tg://user?id=900000"
    assert "rank_most_active_members" in tool_names()


def test_markdown_renderer_supports_hidden_links_and_escapes_html():
    rendered = render_markdown(
        "[Artist — Song](https://t.me/c/123/45?a=1&b=2) - **4.56**\nPixel <x>"
    )
    assert rendered == (
        '<a href="https://t.me/c/123/45?a=1&amp;b=2">Artist — Song</a>'
        " - <b>4.56</b>\nPixel &lt;x&gt;"
    )
    assert "<a href" not in render_markdown("[x](javascript:alert(1))")
    mention = render_markdown("[Pixel](tg://user?id=69242560)")
    assert mention == '<a href="tg://user?id=69242560">Pixel</a>'
