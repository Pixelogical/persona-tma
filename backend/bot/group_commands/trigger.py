"""Trigger and allowlist rules for read-only group commands.

A command starts only when the FIRST word of a group text message is
``persona`` (case-insensitive) or ``پرسونا``. Leading whitespace / bidi marks
are ignored; trailing punctuation after the trigger word is allowed. The bot
must be able to see ordinary group text (BotFather Group Privacy disabled).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional, Set

from models import chat_id_variants

# Whitespace plus bidi controls that Telegram clients sometimes prepend.
_LEADING_IGNORABLE = (
    " \t\r\n\v\f\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
    "\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff"
)
_LEADING_RE = re.compile(f"^[{_LEADING_IGNORABLE}]+")
_TRIGGER_RE = re.compile(r"^(persona|پرسونا)(?=$|[\s,.;:!?،؛؟…])", re.IGNORECASE)
_AFTER_TRIGGER_SEPARATORS = " \t\r\n\v\f\u00a0,.;:!?،؛؟…"

# Local help is answered even when the LLM is unavailable.
_LOCAL_HELP = {"help", "راهنما", "کمک", "?"}


@dataclass(frozen=True)
class Trigger:
    word: str  # matched trigger, as typed
    remainder: str  # command text after the trigger/separators
    reply_language: str  # "fa" or "en"

    @property
    def is_local_help(self) -> bool:
        cleaned = self.remainder.strip().strip(" \t\r\n,.;:!?،؛؟…").casefold()
        return not cleaned or cleaned in _LOCAL_HELP


def _contains_persian(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if (
            0x0600 <= code <= 0x06FF
            or 0x0750 <= code <= 0x077F
            or 0x08A0 <= code <= 0x08FF
            or 0xFB50 <= code <= 0xFDFF
            or 0xFE70 <= code <= 0xFEFF
        ):
            return True
    return False


def _contains_latin(text: str) -> bool:
    return any(("a" <= ch.lower() <= "z") for ch in text)


def detect_reply_language(remainder: str, trigger_word: str) -> str:
    """Persian if the command text contains Persian letters; English if it
    contains Latin letters; if it is only digits/emoji, follow the trigger."""
    if _contains_persian(remainder):
        return "fa"
    if _contains_latin(remainder):
        return "en"
    return "fa" if trigger_word == "پرسونا" else "en"


def parse_trigger(text: Optional[str]) -> Optional[Trigger]:
    """Return trigger + remainder, or None when this is not a command."""
    if not text:
        return None
    stripped = _LEADING_RE.sub("", text, count=1)
    match = _TRIGGER_RE.match(stripped)
    if match is None:
        return None
    word = match.group(1)
    rest = stripped[match.end() :].lstrip(_AFTER_TRIGGER_SEPARATORS)
    remainder = rest.strip()
    return Trigger(
        word=word,
        remainder=remainder,
        reply_language=detect_reply_language(remainder, word),
    )


def parse_chat_id_allowlist(raw: str) -> Set[int]:
    """Parse comma-separated group ids. Invalid entries are ignored (and a
    malformed-only list stays empty, which disables the feature)."""
    ids: Set[int] = set()
    for token in (raw or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            ids.add(int(token))
        except ValueError:
            continue  # malformed entries are ignored; fail closed if none remain
    return ids


def expand_chat_ids(ids: Iterable[int]) -> Set[int]:
    """Both basic-group and supergroup forms count as the same chat."""
    expanded: Set[int] = set()
    for cid in ids:
        expanded.update(chat_id_variants(cid))
    return expanded


def is_allowed_command_chat(chat_id: int, raw_allowlist: Optional[str] = None) -> bool:
    """True only for chats explicitly listed in GROUP_COMMANDS_CHAT_IDS.

    No "any chat" fallback: an empty allowlist disables commands.
    """
    if raw_allowlist is None:
        from config import settings

        raw_allowlist = settings.group_commands_chat_ids
    configured = parse_chat_id_allowlist(raw_allowlist)
    if not configured:
        return False
    return bool(expand_chat_ids(configured) & set(chat_id_variants(chat_id)))