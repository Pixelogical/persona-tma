"""Read-only chart rankings and weighted-rating calculations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select

from assistant_tools.common import ToolError, error_result, success_result, validate_limit
from database import SessionLocal
from models import Song, User, Vote

DEFAULT_PRIOR_VOTES = 10


def _parse_bound(value: Any, name: str, *, end: bool = False) -> Optional[datetime]:
    if value is None or value == "":
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolError(f"'{name}' must be an ISO-8601 date/time") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    if len(text) == 10 and end:
        # A date-only end bound includes the whole day.
        parsed += timedelta(days=1)
    return parsed


def _date_window(
    year: Any,
    start_date: Any,
    end_date: Any,
) -> Tuple[Optional[datetime], Optional[datetime]]:
    start = _parse_bound(start_date, "start_date")
    end = _parse_bound(end_date, "end_date", end=True)
    if year is not None and year != "":
        if isinstance(year, bool):
            raise ToolError("'year' must be a four-digit year")
        try:
            year_int = int(year)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'year' must be a four-digit year") from exc
        if year_int < 1900 or year_int > 2200:
            raise ToolError("'year' must be a four-digit year")
        year_start = datetime(year_int, 1, 1)
        year_end = datetime(year_int + 1, 1, 1)
        start = max(start, year_start) if start is not None else year_start
        end = min(end, year_end) if end is not None else year_end
    if start is not None and end is not None and start >= end:
        raise ToolError("'start_date' must be before 'end_date'")
    return start, end


def _sender_name(first_name: Any, last_name: Any, username: Any) -> Optional[str]:
    full = " ".join(part.strip() for part in (first_name, last_name) if isinstance(part, str) and part.strip())
    if full:
        return full
    if username:
        return str(username)
    return None


def _mention_url(user_id: Any) -> Optional[str]:
    try:
        value = int(user_id)
    except (TypeError, ValueError, OverflowError):
        return None
    return f"tg://user?id={value}" if value > 0 else None


def _song_link(chat_username: Any, chat_id: Any, message_id: Any) -> Optional[str]:
    if message_id is None:
        return None
    username = str(chat_username or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}/{int(message_id)}"
    try:
        raw = str(abs(int(chat_id)))
    except (TypeError, ValueError):
        return None
    # Bot API supergroup ids look like -100XXXXXXXXXX; t.me/c/ links omit 100.
    internal = raw[3:] if raw.startswith("100") and len(raw) >= 11 else raw
    return f"https://t.me/c/{internal}/{int(message_id)}"


def _aggregate_songs(
    session,
    *,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    sender_id: Optional[int] = None,
    sender_username: Optional[str] = None,
) -> List[Dict[str, Any]]:
    stmt = (
        select(
            Song.id,
            Song.title,
            Song.artist,
            Song.chat_id,
            Song.chat_username,
            Song.message_id,
            Song.created_at,
            Song.sender_id,
            User.first_name.label("sender_first_name"),
            User.last_name.label("sender_last_name"),
            User.username.label("sender_username"),
            func.count(Vote.id).label("votes"),
            func.avg(Vote.value).label("average_rating"),
        )
        .outerjoin(User, Song.sender_id == User.id)
        .outerjoin(Vote, Vote.song_id == Song.id)
        .group_by(Song.id, User.id)
    )
    if start is not None:
        stmt = stmt.where(Song.created_at >= start)
    if end is not None:
        stmt = stmt.where(Song.created_at < end)
    if sender_id is not None:
        stmt = stmt.where(Song.sender_id == sender_id)
    if sender_username:
        stmt = stmt.where(func.lower(User.username) == sender_username.lower())
    return [
        {
            "id": int(row.id),
            "title": row.title,
            "artist": row.artist,
            "created_at": row.created_at,
            "votes": int(row.votes or 0),
            "average_rating": float(row.average_rating) if row.average_rating is not None else None,
            "link": _song_link(row.chat_username, row.chat_id, row.message_id),
            "sender_id": row.sender_id,
            "sender_name": _sender_name(
                row.sender_first_name, row.sender_last_name, row.sender_username
            ),
            "sender_username": row.sender_username,
            "chat_id": row.chat_id,
            "message_id": row.message_id,
        }
        for row in session.execute(stmt).all()
    ]


def rank_songs_weighted(
    *,
    year: Any = None,
    start_date: Any = None,
    end_date: Any = None,
    min_votes: Any = 1,
    limit: Any = 20,
    prior_votes: Any = DEFAULT_PRIOR_VOTES,
    sender_id: Any = None,
    sender_username: Any = None,
) -> Dict[str, Any]:
    """Rank songs with the requested Bayesian-style weighted rating formula.

    score = (v/(v+m))*average_rating + (m/(v+m))*global_average_rating

    ``global_average_rating`` is the mean of the average ratings of all rated
    songs in the database (unvoted songs are excluded). Date/year filters apply
    to when songs were added, while the global average always covers the whole
    chart. Ties are broken by more votes first.
    """
    try:
        start, end = _date_window(year, start_date, end_date)
        try:
            min_votes_int = int(min_votes if min_votes is not None else 1)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'min_votes' must be a non-negative integer") from exc
        if isinstance(min_votes, bool) or min_votes_int < 0:
            raise ToolError("'min_votes' must be a non-negative integer")
        try:
            prior = float(prior_votes if prior_votes is not None else DEFAULT_PRIOR_VOTES)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'prior_votes' must be a positive number") from exc
        if prior <= 0:
            raise ToolError("'prior_votes' must be a positive number")
        result_limit = validate_limit(limit, default=20)
        sender_id_int: Optional[int] = None
        if sender_id is not None and sender_id != "":
            if isinstance(sender_id, bool):
                raise ToolError("'sender_id' must be a positive integer")
            try:
                sender_id_int = int(sender_id)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ToolError("'sender_id' must be a positive integer") from exc
            if sender_id_int <= 0:
                raise ToolError("'sender_id' must be a positive integer")
        username_filter = str(sender_username or "").strip().lstrip("@") or None

        session = SessionLocal()
        try:
            all_songs = _aggregate_songs(session)
            rated = [
                row for row in all_songs
                if row["votes"] > 0 and row["average_rating"] is not None
            ]
            if not rated:
                return success_result(
                    results=[],
                    count=0,
                    total_rated_songs=0,
                    global_average_rating=None,
                    formula="(votes/(votes+prior_votes))*average_rating + (prior_votes/(votes+prior_votes))*global_average_rating",
                    prior_votes=prior,
                    filters={"year": year, "start_date": start_date, "end_date": end_date, "min_votes": min_votes_int},
                )
            global_average = sum(row["average_rating"] for row in rated) / len(rated)

            if (
                start is not None
                or end is not None
                or sender_id_int is not None
                or username_filter
            ):
                candidates = _aggregate_songs(
                    session,
                    start=start,
                    end=end,
                    sender_id=sender_id_int,
                    sender_username=username_filter,
                )
            else:
                candidates = all_songs
        finally:
            session.close()

        ranked: List[Dict[str, Any]] = []
        for row in candidates:
            votes = row["votes"]
            avg = row["average_rating"]
            if votes <= 0 or avg is None or votes < min_votes_int:
                continue
            denominator = votes + prior
            score = (votes / denominator) * avg + (prior / denominator) * global_average
            ranked.append(
                {
                    "id": row["id"],
                    "title": row["title"],
                    "artist": row["artist"],
                    "link": row["link"],
                    "sender_name": row["sender_name"],
                    "sender_username": row["sender_username"],
                    "chat_id": row["chat_id"],
                    "message_id": row["message_id"],
                    "votes": votes,
                    "average_rating": round(avg, 4),
                    "score": round(score, 6),
                    "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                }
            )
        ranked.sort(
            key=lambda item: (
                -item["score"],
                -item["votes"],
                -item["average_rating"],
                item["id"],
            )
        )
        for index, item in enumerate(ranked, start=1):
            item["rank"] = index
        return success_result(
            results=ranked[:result_limit],
            count=min(len(ranked), result_limit),
            matched_count=len(ranked),
            total_rated_songs=len(rated),
            global_average_rating=round(global_average, 6),
            formula="(votes/(votes+prior_votes))*average_rating + (prior_votes/(votes+prior_votes))*global_average_rating",
            prior_votes=prior,
            filters={
                "year": int(year) if year not in (None, "") else None,
                "start_date": start.isoformat() if start else None,
                "end_date": end.isoformat() if end else None,
                "min_votes": min_votes_int,
                "sender_id": sender_id_int,
                "sender_username": username_filter,
            },
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        return error_result("Could not rank songs")


def rank_members_by_song_taste(
    *,
    year: Any = None,
    start_date: Any = None,
    end_date: Any = None,
    minimum_votes: Any = 10,
    min_votes: Any = None,
    limit: Any = 5,
    top_songs: Any = 3,
    prior_votes: Any = DEFAULT_PRIOR_VOTES,
    top_rated_songs: Any = 0,
    minimum_rated_songs: Any = 0,
) -> Dict[str, Any]:
    """Rank members by the average ratings of the songs they shared.

    Each rated song contributes equally: the member's average_rating is the
    mean of the individual average_rating values of songs they shared in the
    period (not a pooled average over all votes). That member average is then
    smoothed with the same Bayesian formula used for songs:
    score=(votes/(votes+prior))*avg+(prior/(votes+prior))*global_avg, where
    votes is the total votes received by their rated songs. Global average is
    the mean of average ratings of all rated songs. Returns a Telegram mention
    URL and each member's best songs with links.
    """
    try:
        start, end = _date_window(year, start_date, end_date)
        raw_min_votes = minimum_votes if min_votes is None else min_votes
        try:
            min_votes_int = int(raw_min_votes if raw_min_votes is not None else 10)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'minimum_votes' must be a non-negative integer") from exc
        if isinstance(raw_min_votes, bool) or min_votes_int < 0:
            raise ToolError("'minimum_votes' must be a non-negative integer")
        try:
            prior = float(prior_votes if prior_votes is not None else DEFAULT_PRIOR_VOTES)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'prior_votes' must be a positive number") from exc
        if prior <= 0:
            raise ToolError("'prior_votes' must be a positive number")
        result_limit = validate_limit(limit, default=5)
        try:
            top_limit = int(top_songs if top_songs is not None else 3)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'top_songs' must be between 0 and 10") from exc
        if isinstance(top_songs, bool) or top_limit < 0 or top_limit > 10:
            raise ToolError("'top_songs' must be between 0 and 10")
        try:
            scoring_limit = int(top_rated_songs if top_rated_songs is not None else 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'top_rated_songs' must be between 0 and 100") from exc
        if isinstance(top_rated_songs, bool) or scoring_limit < 0 or scoring_limit > 100:
            raise ToolError("'top_rated_songs' must be between 0 and 100")
        try:
            min_rated_int = int(
                minimum_rated_songs if minimum_rated_songs is not None else 0
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError("'minimum_rated_songs' must be a non-negative integer") from exc
        if isinstance(minimum_rated_songs, bool) or min_rated_int < 0:
            raise ToolError("'minimum_rated_songs' must be a non-negative integer")

        session = SessionLocal()
        try:
            all_songs = _aggregate_songs(session)
            rated = [
                row for row in all_songs
                if row["votes"] > 0 and row["average_rating"] is not None
            ]
            if not rated:
                return success_result(results=[], count=0, matched_count=0, global_average_rating=None)
            global_average = sum(row["average_rating"] for row in rated) / len(rated)

            if start is not None or end is not None:
                member_songs = _aggregate_songs(session, start=start, end=end)
            else:
                member_songs = all_songs
        finally:
            session.close()

        grouped: Dict[int, Dict[str, Any]] = {}
        for song in member_songs:
            user_id = song.get("sender_id")
            if user_id is None:
                continue
            entry = grouped.setdefault(
                int(user_id),
                {
                    "user_id": int(user_id),
                    "name": song.get("sender_name"),
                    "username": song.get("sender_username") or None,
                    "votes": 0,
                    "song_average_sum": 0.0,
                    "songs_count": 0,
                    "rated_songs_count": 0,
                    "rated_songs": [],
                },
            )
            # Rule: return the total number of songs shared, but use only
            # rated songs when calculating the user's average and votes.
            entry["songs_count"] += 1
            if song["votes"] <= 0 or song["average_rating"] is None:
                continue
            votes = int(song["votes"])
            avg = float(song["average_rating"])
            denominator = votes + prior
            song_score = (votes / denominator) * avg + (prior / denominator) * global_average
            entry["votes"] += votes
            entry["song_average_sum"] += avg
            entry["rated_songs_count"] += 1
            entry["rated_songs"].append(
                {
                    "votes": votes,
                    "average_rating": avg,
                    "score": song_score,
                }
            )

        ranked: List[Dict[str, Any]] = []
        for entry in grouped.values():
            votes = int(entry["votes"])
            rated_songs_count = int(entry["rated_songs_count"])
            if rated_songs_count <= 0 or votes < min_votes_int:
                continue
            if scoring_limit > 0:
                if rated_songs_count < max(1, min_rated_int):
                    continue
                selected = sorted(
                    entry["rated_songs"],
                    key=lambda item: (
                        -item["score"],
                        -item["votes"],
                        -item["average_rating"],
                    ),
                )[:scoring_limit]
                if len(selected) < max(1, min_rated_int):
                    continue
                # The requested top-N-songs mode: each song already has its
                # Bayesian score; the member's final score is their mean.
                avg = sum(item["average_rating"] for item in selected) / len(selected)
                score = sum(item["score"] for item in selected) / len(selected)
            else:
                # Default mode: mean of all rated songs' average ratings, then
                # confidence smoothing with the member's total votes.
                avg = entry["song_average_sum"] / rated_songs_count
                denominator = votes + prior
                score = (votes / denominator) * avg + (prior / denominator) * global_average
            username = entry["username"]
            ranked.append(
                {
                    "user_id": entry["user_id"],
                    "name": entry["name"],
                    "username": username,
                    "mention_handle": f"@{username}" if username else None,
                    "mention_url": _mention_url(entry["user_id"]),
                    "votes": votes,
                    "average_rating": round(avg, 4),
                    "score": round(score, 6),
                    "songs_count": int(entry["songs_count"]),
                    "rated_songs_count": rated_songs_count,
                    "scoring_songs_count": (
                        min(scoring_limit, rated_songs_count) if scoring_limit else rated_songs_count
                    ),
                    "_sort_score": score,
                }
            )
        ranked.sort(
            key=lambda item: (
                -item["_sort_score"],
                -item["votes"],
                item["user_id"],
            )
        )
        for index, item in enumerate(ranked, start=1):
            item.pop("_sort_score", None)
            item["rank"] = index

        results = ranked[:result_limit]
        if top_limit:
            for item in results:
                songs = rank_songs_weighted(
                    sender_id=item["user_id"],
                    year=year,
                    start_date=start_date,
                    end_date=end_date,
                    limit=top_limit,
                    prior_votes=prior,
                )
                item["top_songs"] = songs.get("results", []) if songs.get("success") else []
        else:
            for item in results:
                item["top_songs"] = []

        return success_result(
            results=results,
            count=len(results),
            matched_count=len(ranked),
            total_rated_songs=len(rated),
            global_average_rating=round(global_average, 6),
            prior_votes=prior,
            formula="(votes/(votes+prior_votes))*average_rating + (prior_votes/(votes+prior_votes))*global_average_rating",
            filters={
                "year": int(year) if year not in (None, "") else None,
                "start_date": start.isoformat() if start else None,
                "end_date": end.isoformat() if end else None,
                "minimum_votes": min_votes_int,
                "top_rated_songs": scoring_limit,
                "minimum_rated_songs": min_rated_int,
            },
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        return error_result("Could not rank members by song taste")


def rank_most_active_members(
    *,
    year: Any = None,
    start_date: Any = None,
    end_date: Any = None,
    limit: Any = 10,
) -> Dict[str, Any]:
    """Rank members by the total number of songs they shared in a period."""
    try:
        start, end = _date_window(year, start_date, end_date)
        result_limit = validate_limit(limit, default=10)
        session = SessionLocal()
        try:
            songs = _aggregate_songs(session, start=start, end=end)
        finally:
            session.close()

        grouped: Dict[int, Dict[str, Any]] = {}
        for song in songs:
            user_id = song.get("sender_id")
            if user_id is None:
                continue
            entry = grouped.setdefault(
                int(user_id),
                {
                    "user_id": int(user_id),
                    "name": song.get("sender_name"),
                    "username": song.get("sender_username") or None,
                    "songs_count": 0,
                },
            )
            entry["songs_count"] += 1

        ranked = list(grouped.values())
        ranked.sort(key=lambda item: (-item["songs_count"], item["user_id"]))
        for index, item in enumerate(ranked, start=1):
            username = item["username"]
            item["rank"] = index
            item["mention_handle"] = f"@{username}" if username else None
            item["mention_url"] = _mention_url(item["user_id"])
        return success_result(
            results=ranked[:result_limit],
            count=min(len(ranked), result_limit),
            matched_count=len(ranked),
            filters={
                "year": int(year) if year not in (None, "") else None,
                "start_date": start.isoformat() if start else None,
                "end_date": end.isoformat() if end else None,
            },
        )
    except ToolError as exc:
        return error_result(exc.message, **exc.extra)
    except Exception:
        return error_result("Could not rank most active members")


__all__ = [
    "rank_most_active_members",
    "rank_members_by_song_taste",
    "rank_songs_weighted",
]
