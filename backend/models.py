import re
from datetime import datetime
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base

_WS_RE = re.compile(r"\s+")


def normalize_meta(value: Optional[str]) -> str:
    return _WS_RE.sub(" ", (value or "").strip()).casefold()


def norm_key(title: Optional[str], artist: Optional[str]) -> str:
    """Stable key used to detect duplicate songs (same title + artist)."""
    return f"{normalize_meta(title)}|{normalize_meta(artist)}"


# ---------------- genre tags ----------------
# Stored comma-separated on Song.tags, normalized to lowercase ascii words
# joined by underscores ("indie-rock" / "Synth Pop" -> indie_rock, synth_pop).
MAX_SONG_TAGS = 12
_HASHTAG_RE = re.compile(r"(?:(?<=\s)|(?<=^))#([A-Za-z][A-Za-z0-9_-]*)")
_TAG_WORD_JOIN_RE = re.compile(r"[\s\-._]+")
_TAG_ALLOWED_RE = re.compile(r"[a-z][a-z0-9_]{0,23}")


def normalize_tag(raw: Optional[str]) -> Optional[str]:
    """lowercase, words joined with underscores, english letters/digits only.
    Returns None when the value is not a usable tag."""
    tag = _TAG_WORD_JOIN_RE.sub("_", (raw or "").strip().lstrip("#")).lower()
    tag = re.sub(r"_+", "_", tag).strip("_")
    return tag if _TAG_ALLOWED_RE.fullmatch(tag) else None


def parse_tags(csv: Optional[str]) -> List[str]:
    return [t for t in (csv or "").split(",") if t]


def merge_tags(existing: Optional[str], new_tags: List[str]) -> str:
    """Existing + new tags, deduped, capped by count and by the 255-char
    column — order preserved."""
    out: List[str] = []
    for tag in parse_tags(existing) + [normalize_tag(t) for t in new_tags]:
        if not tag or tag in out:
            continue
        if len(out) >= MAX_SONG_TAGS or len(",".join(out + [tag])) > 255:
            break
        out.append(tag)
    return ",".join(out)


def extract_hashtags(text: Optional[str]) -> List[str]:
    """English hashtags in order of first appearance (#pop -> pop)."""
    tags: List[str] = []
    for match in _HASHTAG_RE.finditer(text or ""):
        tag = normalize_tag(match.group(1))
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def chat_id_variants(cid: int) -> List[int]:
    """The same group id in both forms it appears in: basic-group
    (-3784999585) and supergroup (-1003784999585). The canonical -100
    form comes FIRST — that is the only one the Bot API accepts when
    forwarding messages out of a supergroup."""
    bare = str(cid).lstrip("-")
    if bare.startswith("100"):
        return [cid, int("-" + bare[3:])]
    return [int("-100" + bare), cid]


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    first_name: Mapped[str] = mapped_column(String(128), default="")
    last_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    # profile extras
    bio: Mapped[Optional[str]] = mapped_column(String(280), nullable=True)
    avatar: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    mbti: Mapped[str] = mapped_column(String(4), default="XXXX", nullable=False)
    enneagram: Mapped[str] = mapped_column(String(3), default="XwX", nullable=False)
    socionics: Mapped[str] = mapped_column(String(3), default="XXX", nullable=False)

    votes: Mapped[List["Vote"]] = relationship(back_populates="user")
    songs: Mapped[List["Song"]] = relationship(back_populates="sender")
    playlists: Mapped[List["Playlist"]] = relationship(
        back_populates="owner", cascade="all, delete-orphan"
    )

    @property
    def display_name(self) -> str:
        name = " ".join(p for p in (self.first_name, self.last_name) if p)
        return name or self.username or f"user{self.id}"


class Song(Base):
    __tablename__ = "songs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    file_id: Mapped[str] = mapped_column(String(512))
    file_unique_id: Mapped[str] = mapped_column(String(255), index=True)
    chat_id: Mapped[int] = mapped_column(Integer, index=True)
    message_id: Mapped[int] = mapped_column(Integer)
    chat_username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    title: Mapped[str] = mapped_column(String(255), default="Unknown title")
    artist: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    genre: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    duration: Mapped[int] = mapped_column(Integer, default=0)

    # duplicate detection (same normalized title + artist)
    norm_key: Mapped[Optional[str]] = mapped_column(
        String(512), nullable=True, index=True
    )
    # last.fm enrichment
    listeners: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cover_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    tags: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    enriched_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )  # last enrichment attempt (success or not) — drives retry backoff

    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True
    )

    sender: Mapped["User"] = relationship(back_populates="songs")
    votes: Mapped[List["Vote"]] = relationship(
        back_populates="song", cascade="all, delete-orphan"
    )
    playlist_links: Mapped[List["PlaylistSong"]] = relationship(
        back_populates="song", cascade="all, delete-orphan"
    )

    @property
    def avg_rating(self) -> float:
        if not self.votes:
            return 0.0
        return sum(v.value for v in self.votes) / len(self.votes)

    @property
    def vote_count(self) -> int:
        return len(self.votes)


class Vote(Base):
    __tablename__ = "votes"
    __table_args__ = (UniqueConstraint("song_id", "user_id", name="uq_vote_song_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    song_id: Mapped[int] = mapped_column(ForeignKey("songs.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    value: Mapped[int] = mapped_column(Integer)  # 1..5 stars
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    song: Mapped["Song"] = relationship(back_populates="votes")
    user: Mapped["User"] = relationship(back_populates="votes")


class Playlist(Base):
    __tablename__ = "playlists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    owner: Mapped["User"] = relationship(back_populates="playlists")
    playlist_songs: Mapped[List["PlaylistSong"]] = relationship(
        back_populates="playlist",
        cascade="all, delete-orphan",
        order_by="PlaylistSong.position",
    )

    @property
    def songs(self) -> List["Song"]:
        return [ps.song for ps in self.playlist_songs]


class PlaylistSong(Base):
    __tablename__ = "playlist_songs"
    __table_args__ = (
        UniqueConstraint("playlist_id", "song_id", name="uq_playlist_song"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    playlist_id: Mapped[int] = mapped_column(
        ForeignKey("playlists.id"), index=True
    )
    song_id: Mapped[int] = mapped_column(ForeignKey("songs.id"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    playlist: Mapped["Playlist"] = relationship(back_populates="playlist_songs")
    song: Mapped["Song"] = relationship(back_populates="playlist_links")


class Pin(Base):
    __tablename__ = "pins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    song_id: Mapped[int] = mapped_column(ForeignKey("songs.id"), index=True)
    pinned_by_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    link: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    song: Mapped["Song"] = relationship()
    pinned_by: Mapped["User"] = relationship()


class ProfileComment(Base):
    __tablename__ = "profile_comments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), index=True
    )
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    text: Mapped[str] = mapped_column(String(280))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, index=True
    )

    profile_user: Mapped["User"] = relationship(foreign_keys=[profile_user_id])
    author: Mapped["User"] = relationship(foreign_keys=[author_id])


class ChatMessage(Base):
    """Archived Telegram message stored by Persona's own database.

    Telegram Bot API cannot fetch arbitrary historical chat messages, so this
    table is the durable source for chat-history search/context/summaries.
    """

    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("chat_id", "message_id", name="uq_chat_message"),
        Index("ix_chat_messages_chat_time", "chat_id", "timestamp"),
        Index("ix_chat_messages_chat_message", "chat_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    message_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    sender_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    sender_username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    sender_display_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    normalized_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    message_type: Mapped[str] = mapped_column(String(32), default="text", nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    reply_to_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    is_edited: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    edited_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    is_forwarded: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    forward_from_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    forward_from_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class PinnedMessage(Base):
    """A message pin event observed by Persona via Telegram Bot API updates."""

    __tablename__ = "pinned_messages"
    __table_args__ = (
        UniqueConstraint("chat_id", "message_id", name="uq_pinned_message"),
        Index("ix_pinned_messages_chat_status", "chat_id", "is_pinned"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    message_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    archived_message_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("chat_messages.id"), nullable=True, index=True
    )
    sender_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sender_username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    sender_display_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pinned_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    pinned_by_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pinned_by_name: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    unpinned_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )


class Reminder(Base):
    """Persistent reminder delivered by the in-process scheduler."""

    __tablename__ = "reminders"
    __table_args__ = (
        Index("ix_reminders_status_time", "status", "remind_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    remind_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)  # naive UTC
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Tehran", nullable=False)
    recurrence: Mapped[str] = mapped_column(String(16), default="once", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    created_by_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_delivery_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class Topic(Base):
    """Generated discussion topic (scheduled or user-requested) and its state.

    Rows are preserved for history and anti-repetition. State lifecycle:
    pending -> generating -> generated -> publishing -> published -> pinning
    -> pinned, with generation_failed / publish_failed / pin_failed states
    for recovery and retry.
    """

    __tablename__ = "topics"
    __table_args__ = (
        UniqueConstraint(
            "source", "scheduled_date", name="uq_topic_source_scheduled_date"
        ),
        Index("ix_topics_chat_status", "chat_id", "status"),
        Index("ix_topics_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="scheduled", nullable=False)
    requested_by_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    requested_subject: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    request_instructions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    change_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    chat_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    telegram_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    pinned_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), default="pending", nullable=False, index=True
    )
    # Local calendar date (YYYY-MM-DD) for the single scheduled daily topic.
    scheduled_date: Mapped[Optional[str]] = mapped_column(
        String(10), nullable=True, index=True
    )
    generation_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    publish_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pin_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    generation_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    publish_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pin_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    edit_version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    ratings: Mapped[List["TopicRating"]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )
    revisions: Mapped[List["TopicRevision"]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )

    @property
    def rating(self) -> float:
        if not self.ratings:
            return 3.0
        return round(sum(r.value for r in self.ratings) / len(self.ratings), 2)

    @property
    def rating_count(self) -> int:
        return len(self.ratings)


class TopicRevision(Base):
    """One in-place edit of a published topic, including pending attempts.

    A pending row is written before Telegram is called. Re-issuing the same
    edit is idempotent (Telegram reports "message is not modified" once it is
    already applied), so startup recovery can safely finish a row left behind
    by a crash between the Telegram call and the database commit.
    """

    __tablename__ = "topic_revisions"
    __table_args__ = (
        UniqueConstraint(
            "topic_id", "edit_version", name="uq_topic_revision_version"
        ),
        Index("ix_topic_revisions_topic_status", "topic_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"), index=True)
    edit_version: Mapped[int] = mapped_column(Integer, nullable=False)
    editor_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    editor_username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    instruction: Mapped[str] = mapped_column(Text, nullable=False)
    old_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    old_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    new_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    new_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    applied_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    topic: Mapped["Topic"] = relationship(back_populates="revisions")


class TopicRating(Base):
    """Per-user 1..5 rating of a bot-published topic."""

    __tablename__ = "topic_ratings"
    __table_args__ = (
        UniqueConstraint("topic_id", "user_id", name="uq_topic_rating_topic_user"),
        Index("ix_topic_ratings_topic", "topic_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    value: Mapped[int] = mapped_column(Integer)  # 1..5 rounded
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    topic: Mapped["Topic"] = relationship(back_populates="ratings")
