from __future__ import annotations

from sqlalchemy import func, select

from models import Playlist, PlaylistSong, Song, User, Vote
from bot.group_commands.intents import CommandIntent
from bot.group_commands.normalize import fold_text
from bot.group_commands.queries import (
    find_replied_song_view,
    search_song_views,
)
from bot.group_commands.service import execute_intent


def _run(db, lang="en", **kwargs):
    intent = CommandIntent(**kwargs)
    return execute_intent(db, intent, lang)


def test_persian_folding_and_search(sample_db):
    assert fold_text("پاييز") == fold_text("پاییز")
    assert fold_text("مي‌رود") == fold_text("میرود")
    assert fold_text("۱۲۳") == "123"

    hits = search_song_views(sample_db, "پاييز", 5)
    assert [song.title for song in hits] == ["پاییز"]

    hits = search_song_views(sample_db, "ميرود", 5)
    assert [song.title for song in hits] == ["می‌رود"]

    hits = search_song_views(sample_db, "می رود", 5)
    assert [song.title for song in hits] == ["می‌رود"]

    hits = search_song_views(sample_db, "dariush", 5)
    assert [song.title for song in hits] == ["Shame Mahtab"]


def test_chart_uses_existing_ranking_and_limits(sample_db):
    result = _run(sample_db, intent="chart", tab="top", limit=1)
    assert result.splitlines()[0] == "🏆 <b>Top of Persona</b>"
    assert "Shame Mahtab" in result
    assert "4.67" in result and "3 votes" in result
    assert "Shoor" not in result and "Duplicate" not in result

    fa = _run(sample_db, "fa", intent="chart", tab="top", limit=2)
    assert fa.splitlines()[0] == "🏆 <b>برترین‌های پرسونا</b>"
    assert "۴.۶۷" in fa and "۳ رأی" in fa

    # Default tab and default limit (5).
    default = _run(sample_db, intent="chart")
    assert "Trending on Persona" in default
    rows = [line for line in default.splitlines() if line.startswith(("🥇", "🥈", "🥉")) or "no ratings yet" in line]
    assert len(rows) == 5


def test_empty_chart_and_get_song_view(db):
    assert "empty" in _run(db, intent="chart")

    from bot.group_commands.queries import get_song_view

    assert get_song_view(db, 9999) is None


def test_search_service_and_not_found(sample_db):
    result = _run(sample_db, intent="search", query="Shame", limit=5)
    assert "Results for “Shame”" in result
    assert "Shame Mahtab" in result and "Dariush" in result

    fa = _run(sample_db, "fa", intent="search", query="پاييز")
    assert "نتایج «پاييز»" in fa and "پاییز" in fa

    missing = _run(sample_db, intent="search", query="zzzz-not-a-song")
    assert "couldn’t find" in missing
    assert _run(sample_db, "fa", intent="search", query="zzzz").startswith("🔍")


def test_song_info_from_reply(sample_db):
    song = search_song_views(sample_db, "Shame Mahtab", 1)[0]
    result = execute_intent(
        sample_db,
        CommandIntent(intent="song_info", target="reply"),
        "en",
        reply_song=song,
    )
    assert "Shame Mahtab" in result
    assert "Artist:</b> Dariush" in result
    assert "4.67 / 5" in result and "3 votes" in result
    assert "Shared by:</b> Alice A" in result
    assert "Tags:</b> pop, retro" in result
    assert "last.fm listeners:</b> 1,234,567" in result


def test_song_info_reply_target_without_charted_song(sample_db):
    result = execute_intent(
        sample_db,
        CommandIntent(intent="song_info", target="reply"),
        "en",
        has_reply_target=True,
    )
    assert "isn’t a charted song" in result

    fa = execute_intent(
        sample_db,
        CommandIntent(intent="song_info", target="reply"),
        "fa",
        has_reply_target=True,
    )
    assert "آهنگ چارت‌شده نیست" in fa


def test_song_info_query_exact_ambiguous_and_missing(sample_db):
    exact = _run(sample_db, intent="song_info", query="Shame Mahtab")
    assert "Shame Mahtab" in exact and "Rating:" in exact

    # One exact match wins over other partial matches.
    partial = _run(sample_db, intent="search", query="Artist", limit=10)
    assert "Duplicate Title" in partial

    ambiguous = _run(sample_db, intent="song_info", query="Duplicate Title")
    assert "Which song do you mean?" in ambiguous
    assert "Artist A" in ambiguous and "Artist B" in ambiguous

    missing = _run(sample_db, intent="song_info", query="zzzz")
    assert "No charted song matches" in missing


def test_low_confidence_asks_for_clarification(sample_db):
    result = _run(sample_db, intent="chart", tab="top", confidence=0.2)
    assert "not sure what you’re asking" in result
    assert "Shame Mahtab" not in result


def test_top_voters_order_limit_and_fa(sample_db):
    result = _run(sample_db, intent="top_voters")
    assert "Top voters" in result
    assert result.index("Alice A") < result.index("Bob") < result.index("Sara")
    assert "🥇 <b>Alice A</b> — 10 points · 2 votes" in result
    assert "🥈 <b>Bob</b> — 5 points · 2 votes" in result
    assert "🥉 <b>Sara</b> — 0 points · 1 vote" in result

    limited = _run(sample_db, intent="top_voters", limit=2)
    assert "Sara" not in limited

    fa = _run(sample_db, "fa", intent="top_voters")
    assert "برترین رأی‌دهنده‌ها" in fa and "۱۰ امتیاز" in fa


def test_playlists_list_owner_filter_and_limit(sample_db):
    result = _run(sample_db, intent="playlists")
    assert "Public playlists" in result
    assert "Road Trip" in result and "Chill" in result and "Empty" in result

    limited = _run(sample_db, intent="playlists", limit=1)
    assert limited.count("•") == 1

    sara = _run(sample_db, intent="playlists", owner="sara")
    assert "Public playlists by sara" in sara
    assert "Empty" in sara and "Road Trip" not in sara

    partial_owner = _run(sample_db, intent="playlists", owner="ali")
    assert "Road Trip" in partial_owner and "Chill" not in partial_owner

    none = _run(sample_db, intent="playlists", owner="nobody")
    assert "couldn’t find a public playlist" in none

    mine = execute_intent(
        sample_db,
        CommandIntent(intent="playlists", mine=True),
        "en",
        requester_id=101,
    )
    assert "Your public playlists" in mine and "Road Trip" in mine
    assert "Chill" not in mine and "Empty" not in mine

    mine_empty = execute_intent(
        sample_db,
        CommandIntent(intent="playlists", mine=True),
        "en",
        requester_id=999,
    )
    assert "don’t have any public playlists" in mine_empty

    mine_fa = execute_intent(
        sample_db,
        CommandIntent(intent="playlists", mine=True),
        "fa",
        requester_id=101,
    )
    assert "لیست‌پلی‌های عمومی تو" in mine_fa


def test_playlist_info_exact_ambiguous_empty_and_missing(sample_db):
    chill = _run(sample_db, intent="playlist_info", query="Chill")
    assert "Chill" in chill and "Bob" in chill
    assert "1 track" in chill and "پاییز" in chill

    empty = _run(sample_db, intent="playlist_info", query="Empty")
    assert "This playlist is empty." in empty

    ambiguous = _run(sample_db, intent="playlist_info", query="Road Trip")
    assert "Which playlist do you mean?" in ambiguous
    assert "Alice A" in ambiguous and "Bob" in ambiguous
    assert "Shoor" not in ambiguous  # choices don't dump the songs

    partial = _run(sample_db, intent="playlist_info", query="Road")
    assert "Which playlist do you mean?" in partial

    missing = _run(sample_db, intent="playlist_info", query="Nope")
    assert "couldn’t find a public playlist" in missing

    fa = _run(sample_db, "fa", intent="playlist_info", query="Chill")
    assert "۱ آهنگ" in fa


def test_help_unsupported_and_escaping(sample_db):
    assert "Persona group commands" in _run(sample_db, intent="help")
    assert "دستورهای گروهی پرسونا" in _run(sample_db, "fa", intent="help")
    assert "From chat I can only show" in _run(sample_db, intent="unsupported")
    assert "فقط می‌تونم" in _run(sample_db, "fa", intent="unsupported")

    alice = sample_db.scalar(select(User).where(User.id == 101))
    evil = Song(
        file_id="evil",
        file_unique_id="evil-unique",
        chat_id=-1003784999585,
        message_id=50001,
        title="<b>Evil</b> & Co",
        artist="<script>alert(1)</script>",
        duration=1,
        norm_key="evil|evil",
        sender_id=alice.id,
    )
    sample_db.add(evil)
    sample_db.commit()
    result = _run(sample_db, intent="song_info", query="Evil")
    assert "&lt;b&gt;Evil&lt;/b&gt; &amp; Co" in result
    assert "<b>Evil" not in result
    assert "<script>" not in result
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in result


def test_replied_song_resolution(sample_db):
    by_unique = find_replied_song_view(
        sample_db,
        -3784999585,
        file_unique_id="s-shame",
        message_id=None,
    )
    assert by_unique is not None and by_unique.title == "Shame Mahtab"

    song_row = sample_db.scalar(select(Song).where(Song.id == by_unique.id))
    by_message = find_replied_song_view(
        sample_db,
        -3784999585,
        file_unique_id=None,
        message_id=song_row.message_id,
    )
    assert by_message is not None and by_message.id == by_unique.id

    none = find_replied_song_view(
        sample_db, -3784999585, file_unique_id="nope", message_id=999999
    )
    assert none is None


def test_executing_commands_never_writes_to_the_database(sample_db):
    tables = [User, Song, Vote, Playlist, PlaylistSong]
    before = {model.__name__: sample_db.scalar(select(func.count()).select_from(model)) for model in tables}

    song = search_song_views(sample_db, "Shame", 1)[0]
    execute_intent(
        sample_db, CommandIntent(intent="song_info", target="reply"), "en", reply_song=song
    )
    execute_intent(sample_db, CommandIntent(intent="chart", tab="top"), "fa")
    execute_intent(sample_db, CommandIntent(intent="top_voters"), "en")
    execute_intent(sample_db, CommandIntent(intent="playlists"), "en")
    execute_intent(sample_db, CommandIntent(intent="playlist_info", query="Chill"), "fa")
    sample_db.expire_all()

    after = {model.__name__: sample_db.scalar(select(func.count()).select_from(model)) for model in tables}
    assert after == before