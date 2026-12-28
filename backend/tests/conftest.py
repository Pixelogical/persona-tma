from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from database import Base  # noqa: E402
from models import Playlist, PlaylistSong, Song, User, Vote  # noqa: E402


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _user(db, uid, first_name, username, points, last_name=None):
    user = User(
        id=uid,
        first_name=first_name,
        last_name=last_name,
        username=username,
        points=points,
        mbti="XXXX",
        enneagram="XwX",
        socionics="XXX",
    )
    db.add(user)
    return user


def _song(
    db,
    *,
    title,
    artist,
    sender,
    unique,
    created_days_ago=0,
    tags=None,
    listeners=None,
):
    now = datetime.utcnow()
    song = Song(
        file_id="file-" + unique,
        file_unique_id=unique,
        chat_id=-1003784999585,
        message_id=abs(hash(unique)) % 1_000_000 + 1,
        chat_username="persona_test",
        title=title,
        artist=artist,
        duration=200,
        norm_key=f"{title}|{artist}",
        tags=tags,
        listeners=listeners,
        sender_id=sender.id,
        created_at=now - timedelta(days=created_days_ago),
    )
    db.add(song)
    return song


def _vote(db, song, user, value, days_ago=0):
    db.add(
        Vote(
            song_id=song.id,
            user_id=user.id,
            value=value,
            created_at=datetime.utcnow() - timedelta(days=days_ago),
        )
    )


def _playlist(db, name, owner, songs, *, days_ago=0):
    playlist = Playlist(
        name=name,
        owner_id=owner.id,
        created_at=datetime.utcnow() - timedelta(days=days_ago),
    )
    db.add(playlist)
    db.flush()
    for position, song in enumerate(songs):
        db.add(
            PlaylistSong(
                playlist_id=playlist.id,
                song_id=song.id,
                position=position,
            )
        )
    return playlist


@pytest.fixture
def sample_db(db):
    alice = _user(db, 101, "Alice", "alice", 10, last_name="A")
    bob = _user(db, 102, "Bob", "bob", 5)
    sara = _user(db, 103, "Sara", "sara", 0)
    db.flush()

    shame = _song(
        db,
        title="Shame Mahtab",
        artist="Dariush",
        sender=alice,
        unique="s-shame",
        created_days_ago=1,
        tags="pop,retro",
        listeners=1234567,
    )
    shoor = _song(
        db,
        title="Shoor",
        artist="Iraj",
        sender=bob,
        unique="s-shoor",
        created_days_ago=2,
        listeners=1000,
    )
    autumn = _song(
        db,
        title="پاییز",
        artist="داریوش",
        sender=sara,
        unique="s-autumn",
        created_days_ago=3,
    )
    mravad = _song(
        db,
        title="می‌رود",
        artist="X",
        sender=alice,
        unique="s-miravad",
        created_days_ago=4,
    )
    dup_a = _song(
        db,
        title="Duplicate Title",
        artist="Artist A",
        sender=alice,
        unique="s-dup-a",
        created_days_ago=5,
    )
    dup_b = _song(
        db,
        title="Duplicate Title",
        artist="Artist B",
        sender=bob,
        unique="s-dup-b",
        created_days_ago=6,
    )
    db.flush()

    _vote(db, shame, alice, 5, days_ago=0)
    _vote(db, shame, bob, 4, days_ago=1)
    _vote(db, shame, sara, 5, days_ago=1)
    _vote(db, shoor, alice, 4, days_ago=0)
    _vote(db, shoor, bob, 5, days_ago=0)

    _playlist(db, "Road Trip", alice, [shame, shoor], days_ago=3)
    _playlist(db, "Chill", bob, [autumn], days_ago=2)
    _playlist(db, "Road Trip", bob, [shoor], days_ago=1)
    _playlist(db, "Empty", sara, [], days_ago=4)
    db.commit()
    db.expire_all()
    return db