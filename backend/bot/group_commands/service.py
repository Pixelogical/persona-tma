"""Execute a validated read-only intent and render a localized reply."""
from __future__ import annotations

from typing import List, Optional, Sequence

from sqlalchemy.orm import Session

from schemas import SongOut
from bot.group_commands import render
from bot.group_commands.intents import CommandIntent
from bot.group_commands.normalize import fold_text
from bot.group_commands.queries import (
    MAX_PLAYLIST_RESULTS,
    MAX_SEARCH_RESULTS,
    PlaylistRow,
    chart_songs,
    find_playlists,
    get_playlist_row,
    list_playlists,
    search_song_views,
    top_voters,
)

LOW_CONFIDENCE = 0.55


def _clamp(value: Optional[int], default: int, low: int, high: int) -> int:
    if value is None:
        return default
    return max(low, min(high, int(value)))


def _exact_song_matches(songs: Sequence[SongOut], query: str) -> List[SongOut]:
    q = fold_text(query)
    if not q:
        return []
    exact: List[SongOut] = []
    for song in songs:
        title = fold_text(song.title)
        full = f"{title} {fold_text(song.artist or '')}".strip()
        if q == title or q == full:
            exact.append(song)
    return exact


def _exact_playlist_matches(rows: Sequence[PlaylistRow], query: str) -> List[PlaylistRow]:
    q = fold_text(query)
    if not q:
        return []
    return [row for row in rows if fold_text(row.name) == q]


def execute_intent(
    db: Session,
    intent: CommandIntent,
    lang: str,
    *,
    reply_song: Optional[SongOut] = None,
    has_reply_target: bool = False,
    requester_id: Optional[int] = None,
) -> str:
    """Run exactly one read-only query and return the reply HTML.

    ``reply_song`` is the already-resolved chart song behind the Telegram reply,
    if any. No function in this path mutates the database.
    """
    if intent.confidence < LOW_CONFIDENCE:
        return render.render_clarify(lang)

    if intent.intent == "help":
        return render.render_help(lang)

    if intent.intent == "chart":
        tab = intent.tab or "trending"
        limit = _clamp(intent.limit, 5, 1, 10)
        songs = chart_songs(db, tab, limit)
        return render.render_chart(lang, tab, songs)

    if intent.intent == "search":
        query = (intent.query or "").strip()
        if not query:
            return render.render_missing_query(lang)
        limit = _clamp(intent.limit, 5, 1, 10)
        songs = search_song_views(db, query, MAX_SEARCH_RESULTS)
        return render.render_search(lang, query, songs[:limit])

    if intent.intent == "song_info":
        if intent.target == "reply":
            if reply_song is not None:
                return render.render_song(lang, reply_song)
            if has_reply_target:
                return render.render_reply_not_song(lang)
            return render.render_missing_query(lang)
        query = (intent.query or "").strip()
        if not query:
            return render.render_missing_query(lang)
        hits = search_song_views(db, query, MAX_SEARCH_RESULTS)
        if not hits:
            return render.render_song_not_found(lang, query)
        if len(hits) == 1:
            return render.render_song(lang, hits[0])
        exact = _exact_song_matches(hits, query)
        if len(exact) == 1:
            return render.render_song(lang, exact[0])
        return render.render_song_choices(lang, query, hits[:5])

    if intent.intent == "top_voters":
        limit = _clamp(intent.limit, 3, 1, 10)
        return render.render_voters(lang, top_voters(db, limit))

    if intent.intent == "playlists":
        limit = _clamp(intent.limit, 5, 1, 10)
        if intent.mine:
            rows = (
                list_playlists(
                    db, owner=None, limit=limit, owner_id=requester_id
                )
                if requester_id is not None
                else []
            )
            return render.render_playlists(lang, rows, mine=True)
        owner = (intent.owner or "").strip() or None
        rows = list_playlists(db, owner=owner, limit=limit)
        return render.render_playlists(lang, rows, owner=owner)

    if intent.intent == "playlist_info":
        query = (intent.query or "").strip()
        if not query:
            return render.render_missing_query(lang)
        rows = find_playlists(db, query, limit=MAX_PLAYLIST_RESULTS)
        if not rows:
            return render.render_playlist_not_found(lang, query)
        exact = _exact_playlist_matches(rows, query)
        if len(exact) == 1:
            chosen_id = exact[0].id
        elif len(rows) == 1:
            chosen_id = rows[0].id
        else:
            choices = (exact or rows)[:5]
            return render.render_playlist_choices(lang, query, choices)
        detail = get_playlist_row(db, chosen_id)
        if detail is None:
            return render.render_playlist_not_found(lang, query)
        return render.render_playlist(lang, detail)

    return render.render_unsupported(lang)