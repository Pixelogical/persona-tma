"""Read-only database queries for group commands.

Nothing in this module writes to the database. The TMA API layer is untouched;
these helpers only read the existing models and normalise search on the bot
side for Persian queries.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from crud import song_to_out, sort_songs
from models import Playlist, PlaylistSong, Song, User, Vote, chat_id_variants
from schemas import SongOut
from bot.group_commands.normalize import fold_text, tokenize_folded

MAX_SEARCH_RESULTS = 25
MAX_PLAYLIST_RESULTS = 25


@dataclass(frozen=True)
class VoterRow:
    rank: int
    name: str
    username: Optional[str]
    points: int
    votes_count: int


@dataclass(frozen=True)
class PlaylistRow:
    id: int
    name: str
    owner_name: str
    owner_username: Optional[str]
    song_count: int
    avg: float
    created_at: Optional[datetime]
    songs: Tuple[SongOut, ...] = ()


def _song_view(db: Session, song: Song) -> SongOut:
    return song_to_out(db, song)


def get_song_view(db: Session, song_id: int) -> Optional[SongOut]:
    song = db.scalar(
        select(Song)
        .where(Song.id == song_id)
        .options(joinedload(Song.sender), selectinload(Song.votes))
    )
    return _song_view(db, song) if song is not None else None


def chart_songs(db: Session, tab: str, limit: int) -> List[SongOut]:
    """Existing chart ordering (trending/new/top), rendered as SongOut."""
    ordered = sort_songs(db, tab)
    return [_song_view(db, song) for song in ordered[: max(0, limit)]]


def search_song_views(db: Session, query: str, limit: int) -> List[SongOut]:
    """Title/artist search tolerant of Persian spelling variants.

    Every query token must hit either the title or the artist (same rule as
    the TMA search), then whole-query matches rank above partial ones.
    """
    tokens = tokenize_folded(query, limit=6)
    if not tokens:
        return []
    q_fold = fold_text(query)
    q_compact = q_fold.replace(" ", "")

    songs = list(
        db.scalars(
            select(Song).options(
                joinedload(Song.sender),
                selectinload(Song.votes).joinedload(Vote.user),
            )
        ).all()
    )

    hits: List[Tuple[int, Song]] = []
    for song in songs:
        title_fold = fold_text(song.title or "")
        artist_fold = fold_text(song.artist or "")
        combined = f"{title_fold} {artist_fold}".strip()
        title_compact = title_fold.replace(" ", "")
        combined_compact = combined.replace(" ", "")
        if not all(
            (token in combined) or (token in combined_compact) for token in tokens
        ):
            continue

        relevance = 0
        if q_fold and (q_fold == title_fold or q_compact == title_compact):
            relevance += 10
        elif q_fold and (
            q_fold in title_fold or (q_compact and q_compact in title_compact)
        ):
            relevance += 5
        if artist_fold and (q_fold == artist_fold or q_fold in artist_fold):
            relevance += 3
        hits.append((relevance, song))

    hits.sort(
        key=lambda item: (
            item[0],
            item[1].vote_count,
            item[1].created_at or datetime.min,
        ),
        reverse=True,
    )
    return [_song_view(db, song) for _, song in hits[: max(0, limit)]]


def find_replied_song_view(
    db: Session,
    chat_id: int,
    *,
    file_unique_id: Optional[str],
    message_id: Optional[int],
) -> Optional[SongOut]:
    """Chart song behind a replied-to Telegram message.

    Matches the existing handler's rules: file_unique_id first, then the
    stored message id in this chat (accepting both group-id forms).
    """
    base = select(Song).options(joinedload(Song.sender), selectinload(Song.votes))
    if file_unique_id:
        song = db.scalars(
            base.where(Song.file_unique_id == file_unique_id).order_by(Song.id.desc())
        ).first()
        if song is not None:
            return _song_view(db, song)
    if message_id is not None:
        song = db.scalars(
            base.where(
                Song.message_id == message_id,
                Song.chat_id.in_(chat_id_variants(chat_id)),
            ).order_by(Song.id.desc())
        ).first()
        if song is not None:
            return _song_view(db, song)
    return None


def top_voters(db: Session, limit: int) -> List[VoterRow]:
    users = list(
        db.scalars(
            select(User)
            .order_by(User.points.desc(), User.id.asc())
            .limit(max(0, limit))
        ).all()
    )
    if not users:
        return []
    ids = [user.id for user in users]
    counts = dict(
        db.execute(
            select(Vote.user_id, func.count(Vote.id))
            .where(Vote.user_id.in_(ids))
            .group_by(Vote.user_id)
        ).all()
    )
    rows: List[VoterRow] = []
    for rank, user in enumerate(users, start=1):
        rows.append(
            VoterRow(
                rank=rank,
                name=user.display_name,
                username=user.username,
                points=user.points or 0,
                votes_count=int(counts.get(user.id, 0)),
            )
        )
    return rows


def _playlist_row(db: Session, playlist: Playlist, *, include_songs: bool) -> PlaylistRow:
    entries = list(playlist.playlist_songs)  # relationship is ordered by position
    songs = tuple(_song_view(db, entry.song) for entry in entries) if include_songs else ()
    rated = [entry.song for entry in entries if entry.song.vote_count]
    avg = (
        round(sum(song.avg_rating for song in rated) / len(rated), 2) if rated else 0.0
    )
    owner = playlist.owner
    return PlaylistRow(
        id=playlist.id,
        name=playlist.name,
        owner_name=owner.display_name if owner is not None else "unknown",
        owner_username=owner.username if owner is not None else None,
        song_count=len(entries),
        avg=avg,
        created_at=playlist.created_at,
        songs=songs,
    )


def _all_playlists(db: Session) -> Sequence[Playlist]:
    return list(
        db.scalars(
            select(Playlist)
            .options(joinedload(Playlist.owner))
            .order_by(Playlist.created_at.desc(), Playlist.id.desc())
        ).all()
    )


def _owner_matches(playlist: Playlist, owner_fold: str) -> bool:
    owner = playlist.owner
    if owner is None:
        return False
    haystack = " ".join(
        part for part in (owner.display_name or "", owner.username or "") if part
    )
    return owner_fold in fold_text(haystack)


def list_playlists(
    db: Session,
    *,
    owner: Optional[str],
    limit: int,
    owner_id: Optional[int] = None,
) -> List[PlaylistRow]:
    playlists = _all_playlists(db)
    owner_fold = fold_text(owner or "")
    if owner_id is not None:
        playlists = [pl for pl in playlists if pl.owner_id == owner_id]
    elif owner_fold:
        playlists = [pl for pl in playlists if _owner_matches(pl, owner_fold)]
    return [
        _playlist_row(db, playlist, include_songs=False)
        for playlist in playlists[: max(0, limit)]
    ]


def find_playlists(
    db: Session, query: str, *, limit: int = MAX_PLAYLIST_RESULTS
) -> List[PlaylistRow]:
    """Playlist candidates for a name query; exact folded names win."""
    q_fold = fold_text(query)
    if not q_fold:
        return []
    matches = [pl for pl in _all_playlists(db) if q_fold in fold_text(pl.name)]
    exact = [pl for pl in matches if fold_text(pl.name) == q_fold]
    chosen = exact or matches
    return [
        _playlist_row(db, playlist, include_songs=False)
        for playlist in chosen[:limit]
    ]


def get_playlist_row(db: Session, playlist_id: int) -> Optional[PlaylistRow]:
    playlist = db.scalar(
        select(Playlist)
        .where(Playlist.id == playlist_id)
        .options(
            joinedload(Playlist.owner),
            selectinload(Playlist.playlist_songs).joinedload(PlaylistSong.song),
        )
    )
    return _playlist_row(db, playlist, include_songs=True) if playlist is not None else None