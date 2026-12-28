"""Localized, HTML-safe replies for read-only group commands.

The LLM never writes these messages. Every fact (titles, ratings, votes,
playlists, voters) is rendered from database query results.
"""
from __future__ import annotations

import html
from typing import List, Sequence

from schemas import SongOut
from bot.group_commands.queries import PlaylistRow, VoterRow

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_MEDALS = ("🥇", "🥈", "🥉")

_CHART_TITLES = {
    "en": {
        "trending": "🔥 <b>Trending on Persona</b>",
        "new": "✨ <b>New on Persona</b>",
        "top": "🏆 <b>Top of Persona</b>",
    },
    "fa": {
        "trending": "🔥 <b>پرطرفدارهای پرسونا</b>",
        "new": "✨ <b>تازه‌های پرسونا</b>",
        "top": "🏆 <b>برترین‌های پرسونا</b>",
    },
}


def _esc(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def _localize_digits(value: str, lang: str) -> str:
    return value.translate(_FA_DIGITS) if lang == "fa" else value


def _fmt_int(value: int, lang: str) -> str:
    return _localize_digits(f"{int(value):,}", lang)


def _fmt_rating(value: float, lang: str) -> str:
    return _localize_digits(f"{float(value):.2f}", lang)


def _linked_title(song: SongOut) -> str:
    title = _esc(song.title)
    if song.link:
        return f'<a href="{html.escape(song.link, quote=True)}"><b>{title}</b></a>'
    return f"<b>{title}</b>"


def _artist_suffix(song: SongOut) -> str:
    return f" — {_esc(song.artist)}" if song.artist else ""


def _rating_line(song: SongOut, lang: str) -> str:
    if song.votes:
        votes = _fmt_int(song.votes, lang)
        if lang == "fa":
            return f"⭐ {_fmt_rating(song.avg, lang)} ({votes} رأی)"
        noun = "vote" if song.votes == 1 else "votes"
        return f"⭐ {_fmt_rating(song.avg, lang)} ({votes} {noun})"
    return "— بدون امتیاز" if lang == "fa" else "— no ratings yet"


def _rank(rank: int, lang: str) -> str:
    if 1 <= rank <= len(_MEDALS):
        return _MEDALS[rank - 1]
    return f"{_localize_digits(str(rank), lang)}."


def _song_row(rank: int, song: SongOut, lang: str) -> str:
    return (
        f"{_rank(rank, lang)} {_linked_title(song)}{_artist_suffix(song)} — "
        f"{_rating_line(song, lang)}"
    )


def _song_rows(songs: Sequence[SongOut], lang: str) -> List[str]:
    return [_song_row(index, song, lang) for index, song in enumerate(songs, start=1)]


def render_help(lang: str) -> str:
    if lang == "fa":
        return (
            "🎧 <b>دستورهای گروهی پرسونا</b>\n\n"
            "پیامت را با <b>پرسونا</b> شروع کن و به فارسی یا انگلیسی بپرس. "
            "فعلاً فقط می‌توانم چارت را بخوانم:\n\n"
            "• <code>پرسونا ۵ آهنگ برتر</code> — چارت: پرطرفدار، تازه یا برتر\n"
            "• <code>پرسونا آهنگ‌های داریوش</code> — جست‌وجوی آهنگ\n"
            "• <code>پرسونا اطلاعات آهنگ سلام</code> — جزئیات یک آهنگ "
            "(یا با ریپلای روی آهنگ: <code>پرسونا اطلاعات</code>)\n"
            "• <code>پرسونا برترین رأی‌دهنده‌ها</code> — جدول رأی‌دهنده‌ها\n"
            "• <code>پرسونا لیست‌پلی‌های سارا</code> — لیست‌پلی‌های عمومی\n"
            "• <code>پرسونا لیست‌پلی سفر</code> — آهنگ‌های یک لیست‌پلی\n\n"
            "فقط پیام‌هایی دستور حساب می‌شوند که <b>اولین کلمه‌شان</b> "
            "<code>persona</code> یا <code>پرسونا</code> باشد. "
            "فعلاً نمی‌توانم از چت امتیاز بدم، چیزی رو ویرایش کنم، "
            "آهنگ پخش کنم یا پین کنم."
        )
    return (
        "🎧 <b>Persona group commands</b>\n\n"
        "Start your message with <b>persona</b> and ask in English or Persian. "
        "I can only read the chart for now:\n\n"
        "• <code>persona top 5 songs</code> — chart: trending, new, or top\n"
        "• <code>persona songs by Dariush</code> — search songs\n"
        "• <code>persona info about Shame Mahtab</code> — song details "
        "(or reply to a charted song with <code>persona info</code>)\n"
        "• <code>persona top voters</code> — voter leaderboard\n"
        "• <code>persona playlists by Sara</code> — public playlists\n"
        "• <code>persona playlist Road Trip</code> — tracks in one playlist\n\n"
        "Only messages whose <b>first word</b> is <code>persona</code> or "
        "<code>پرسونا</code> are commands. I can’t rate, edit, play, pin, "
        "or moderate from chat yet."
    )


def render_chart(lang: str, tab: str, songs: Sequence[SongOut]) -> str:
    if not songs:
        return "📊 چارت الان خالی است." if lang == "fa" else "📊 The chart is empty right now."
    title = _CHART_TITLES[lang][tab]
    return "\n".join([title, ""] + _song_rows(songs, lang))


def render_search(lang: str, query: str, songs: Sequence[SongOut]) -> str:
    if not songs:
        if lang == "fa":
            return (
                f"🔍 برای «{_esc(query)}» آهنگی پیدا نکردم.\n"
                "نام آهنگ یا خواننده را کمی متفاوت امتحان کن."
            )
        return (
            f"🔍 I couldn’t find a song matching “{_esc(query)}”.\n"
            "Try a different spelling or another title/artist."
        )
    if lang == "fa":
        lines = [f"🔎 <b>نتایج «{_esc(query)}»</b>", ""]
        lines += _song_rows(songs, lang)
        lines += ["", "برای جزئیات: <code>پرسونا اطلاعات آهنگ …</code>"]
    else:
        lines = [f"🔎 <b>Results for “{_esc(query)}”</b>", ""]
        lines += _song_rows(songs, lang)
        lines += ["", "For details: <code>persona info about …</code>"]
    return "\n".join(lines)


def render_song_choices(lang: str, query: str, songs: Sequence[SongOut]) -> str:
    if lang == "fa":
        lines = [f"🎵 <b>کدوم آهنگ رو می‌خوای؟</b> ({_esc(query)})", ""]
        lines += _song_rows(songs, lang)
        lines += ["", "نام آهنگ یا خواننده را دقیق‌تر بنویس و دوباره بپرس."]
    else:
        lines = [f"🎵 <b>Which song do you mean?</b> ({_esc(query)})", ""]
        lines += _song_rows(songs, lang)
        lines += ["", "Send a more specific title or artist and ask again."]
    return "\n".join(lines)


def render_song_not_found(lang: str, query: str) -> str:
    if lang == "fa":
        return (
            f"🔍 آهنگی با «{_esc(query)}» در چارت پیدا نکردم.\n"
            "نام آهنگ یا خواننده را بررسی کن."
        )
    return (
        f"🔍 No charted song matches “{_esc(query)}”.\n"
        "Check the title or artist and try again."
    )


def render_reply_not_song(lang: str) -> str:
    if lang == "fa":
        return (
            "↩️ پیامی که روی‌اش ریپلای کردی آهنگ چارت‌شده نیست.\n"
            "روی یک آهنگ چارت‌شده ریپلای کن یا بنویس "
            "<code>پرسونا اطلاعات آهنگ …</code>."
        )
    return (
        "↩️ The message you replied to isn’t a charted song.\n"
        "Reply to a charted song or use <code>persona info about …</code>."
    )


def render_song(lang: str, song: SongOut) -> str:
    if lang == "fa":
        lines = [f"🎵 {_linked_title(song)}"]
        if song.artist:
            lines.append(f"👤 <b>خواننده:</b> {_esc(song.artist)}")
        if song.votes:
            lines.append(
                f"⭐ <b>امتیاز:</b> {_fmt_rating(song.avg, lang)} از ۵ · "
                f"{_fmt_int(song.votes, lang)} رأی"
            )
        else:
            lines.append("⭐ <b>امتیاز:</b> هنوز رأیی ثبت نشده")
        sender = song.sender.display_name if song.sender is not None else "نامشخص"
        lines.append(f"📤 <b>اشتراک‌گذاشته توسط:</b> {_esc(sender)}")
        if song.tags:
            lines.append(f"🏷 <b>تگ‌ها:</b> {_esc('، '.join(song.tags))}")
        if song.listeners is not None:
            lines.append(
                f"🌍 <b>شنونده‌های last.fm:</b> {_fmt_int(song.listeners, lang)}"
            )
        if song.link:
            lines.append(
                f'🔗 <a href="{html.escape(song.link, quote=True)}">'
                "باز کردن در تلگرام</a>"
            )
        return "\n".join(lines)

    lines = [f"🎵 {_linked_title(song)}"]
    if song.artist:
        lines.append(f"👤 <b>Artist:</b> {_esc(song.artist)}")
    if song.votes:
        noun = "vote" if song.votes == 1 else "votes"
        lines.append(
            f"⭐ <b>Rating:</b> {_fmt_rating(song.avg, lang)} / 5 · "
            f"{_fmt_int(song.votes, lang)} {noun}"
        )
    else:
        lines.append("⭐ <b>Rating:</b> no ratings yet")
    sender = song.sender.display_name if song.sender is not None else "unknown"
    lines.append(f"📤 <b>Shared by:</b> {_esc(sender)}")
    if song.tags:
        lines.append(f"🏷 <b>Tags:</b> {_esc(', '.join(song.tags))}")
    if song.listeners is not None:
        lines.append(
            f"🌍 <b>last.fm listeners:</b> {_fmt_int(song.listeners, lang)}"
        )
    if song.link:
        lines.append(
            f'🔗 <a href="{html.escape(song.link, quote=True)}">'
            "Open in Telegram</a>"
        )
    return "\n".join(lines)


def render_voters(lang: str, voters: Sequence[VoterRow]) -> str:
    if not voters:
        return "🏆 هنوز رأی‌دهنده‌ای نداریم." if lang == "fa" else "🏆 No voters yet."
    if lang == "fa":
        lines = ["🏆 <b>برترین رأی‌دهنده‌ها</b>", ""]
        for voter in voters:
            lines.append(
                f"{_rank(voter.rank, lang)} <b>{_esc(voter.name)}</b> — "
                f"{_fmt_int(voter.points, lang)} امتیاز · "
                f"{_fmt_int(voter.votes_count, lang)} رأی"
            )
        return "\n".join(lines)
    lines = ["🏆 <b>Top voters</b>", ""]
    for voter in voters:
        points = "point" if voter.points == 1 else "points"
        votes = "vote" if voter.votes_count == 1 else "votes"
        lines.append(
            f"{_rank(voter.rank, lang)} <b>{_esc(voter.name)}</b> — "
            f"{_fmt_int(voter.points, lang)} {points} · "
            f"{_fmt_int(voter.votes_count, lang)} {votes}"
        )
    return "\n".join(lines)


def _playlist_meta(row: PlaylistRow, lang: str) -> str:
    if lang == "fa":
        parts = [
            f"{_fmt_int(row.song_count, lang)} آهنگ",
            f"⭐ {_fmt_rating(row.avg, lang)}" if row.avg > 0 else "بدون امتیاز",
        ]
        return " · ".join(parts)
    tracks = "track" if row.song_count == 1 else "tracks"
    parts = [
        f"{_fmt_int(row.song_count, lang)} {tracks}",
        f"⭐ {_fmt_rating(row.avg, lang)} avg" if row.avg > 0 else "no ratings yet",
    ]
    return " · ".join(parts)


def render_playlists(
    lang: str,
    rows: Sequence[PlaylistRow],
    *,
    owner: str | None = None,
    mine: bool = False,
) -> str:
    if not rows:
        if lang == "fa":
            if mine:
                return "🎶 هنوز لیست‌پلی عمومی‌ای نداری."
            if owner:
                return f"🎶 لیست‌پلی عمومی‌ای از «{_esc(owner)}» پیدا نکردم."
            return "🎶 هنوز لیست‌پلی عمومی‌ای نداریم."
        if mine:
            return "🎶 You don’t have any public playlists yet."
        if owner:
            return f"🎶 I couldn’t find a public playlist by “{_esc(owner)}”."
        return "🎶 There are no public playlists yet."

    if lang == "fa":
        if mine:
            header = "🎶 <b>لیست‌پلی‌های عمومی تو</b>"
        elif owner:
            header = f"🎶 <b>لیست‌پلی‌های عمومی {_esc(owner)}</b>"
        else:
            header = "🎶 <b>لیست‌پلی‌های عمومی</b>"
    else:
        if mine:
            header = "🎶 <b>Your public playlists</b>"
        elif owner:
            header = f"🎶 <b>Public playlists by {_esc(owner)}</b>"
        else:
            header = "🎶 <b>Public playlists</b>"
    lines = [header, ""]
    for row in rows:
        lines.append(
            f"• <b>{_esc(row.name)}</b> — {_esc(row.owner_name)} · "
            f"{_playlist_meta(row, lang)}"
        )
    return "\n".join(lines)


def render_playlist_choices(
    lang: str, query: str, rows: Sequence[PlaylistRow]
) -> str:
    if lang == "fa":
        lines = [f"🎶 <b>کدوم لیست‌پلی رو می‌خوای؟</b> ({_esc(query)})", ""]
        for row in rows:
            lines.append(
                f"• <b>{_esc(row.name)}</b> — {_esc(row.owner_name)} · "
                f"{_playlist_meta(row, lang)}"
            )
        lines += ["", "نام لیست‌پلی را دقیق‌تر بنویس و دوباره بپرس."]
    else:
        lines = [f"🎶 <b>Which playlist do you mean?</b> ({_esc(query)})", ""]
        for row in rows:
            lines.append(
                f"• <b>{_esc(row.name)}</b> — {_esc(row.owner_name)} · "
                f"{_playlist_meta(row, lang)}"
            )
        lines += ["", "Send a more specific playlist name and ask again."]
    return "\n".join(lines)


def render_playlist(lang: str, playlist: PlaylistRow) -> str:
    if lang == "fa":
        lines = [
            f"🎶 <b>{_esc(playlist.name)}</b>",
            f"👤 {_esc(playlist.owner_name)} · {_playlist_meta(playlist, lang)}",
            "",
        ]
    else:
        lines = [
            f"🎶 <b>{_esc(playlist.name)}</b>",
            f"👤 {_esc(playlist.owner_name)} · {_playlist_meta(playlist, lang)}",
            "",
        ]
    songs = list(playlist.songs)
    if not songs:
        lines.append("این لیست‌پلی خالی است." if lang == "fa" else "This playlist is empty.")
        return "\n".join(lines)
    shown = songs[:10]
    lines += _song_rows(shown, lang)
    remaining = len(songs) - len(shown)
    if remaining:
        if lang == "fa":
            lines += ["", f"… و {_fmt_int(remaining, lang)} آهنگ دیگر"]
        else:
            lines += ["", f"… and {_fmt_int(remaining, lang)} more tracks"]
    return "\n".join(lines)


def render_playlist_not_found(lang: str, query: str) -> str:
    if lang == "fa":
        return (
            f"🎶 لیست‌پلی عمومی‌ای با نام «{_esc(query)}» پیدا نکردم.\n"
            "نام لیست‌پلی را بررسی کن."
        )
    return (
        f"🎶 I couldn’t find a public playlist named “{_esc(query)}”.\n"
        "Check the playlist name and try again."
    )


def render_unsupported(lang: str) -> str:
    if lang == "fa":
        return (
            "🤔 از چت فعلاً فقط می‌تونم چارت، جست‌وجوی آهنگ، جزئیات آهنگ، "
            "برترین رأی‌دهنده‌ها و لیست‌پلی‌های عمومی رو نشون بدم.\n"
            "مثال: <code>پرسونا ۵ آهنگ برتر</code> یا <code>پرسونا راهنما</code>"
        )
    return (
        "🤔 From chat I can only show the chart, song search/details, "
        "top voters, and public playlists right now.\n"
        "Try <code>persona top 5 songs</code> or <code>persona help</code>."
    )


def render_clarify(lang: str) -> str:
    if lang == "fa":
        return (
            "🤔 مطمئن نیستم منظورت چیه. "
            "مثال: <code>پرسونا آهنگ‌های داریوش</code> یا <code>پرسونا راهنما</code>"
        )
    return (
        "🤔 I’m not sure what you’re asking for. "
        "Try <code>persona songs by Dariush</code> or <code>persona help</code>."
    )


def render_missing_query(lang: str) -> str:
    if lang == "fa":
        return (
            "🤔 اسم آهنگ، خواننده یا لیست‌پلی رو هم بنویس.\n"
            "مثال: <code>پرسونا آهنگ‌های داریوش</code>"
        )
    return (
        "🤔 Include a song, artist, or playlist name too.\n"
        "For example: <code>persona songs by Dariush</code>"
    )


def render_error(lang: str) -> str:
    if lang == "fa":
        return "😔 الان نمی‌تونم دستور رو پردازش کنم. چند لحظه بعد دوباره امتحان کن."
    return "😔 I can’t interpret commands right now. Please try again in a moment."


def render_too_long(lang: str, max_chars: int) -> str:
    if lang == "fa":
        return (
            f"✂️ دستور خیلی طولانیه. حداکثر {_fmt_int(max_chars, lang)} کاراکتر مجازه."
        )
    return f"✂️ That command is too long. Keep it under {max_chars} characters."