"""Deterministic trigger detection for Persona group commands and opinions.

A command starts only when the FIRST word of a message is ``persona``
(case-insensitive) or ``پرسونا``, optionally preceded by a mention of the
configured bot username.  Leading whitespace / bidi marks are ignored;
trailing punctuation after the trigger word is allowed.  The bot must be able
to see ordinary group text (BotFather Group Privacy disabled).

Opinion invocations are a strict subset of the same trigger: a bare
``Persona?`` / ``پرسونا؟`` or a short question such as
``Persona, what is your opinion?`` / ``پرسونا، نظرت چیه؟``.  Detection is
pure regex/string normalization so it is cheap and deterministic; no LLM is
called to decide whether a message is a trigger.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Optional, Set

from models import chat_id_variants

# Whitespace plus bidi controls that Telegram clients sometimes prepend.
_LEADING_IGNORABLE = (
    " \t\r\n\v\f\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
    "\u200b\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff"
)
_LEADING_RE = re.compile(f"^[{_LEADING_IGNORABLE}]+")
# Persian trigger: tolerate tatweel/diacritics between letters and optional
# zero-width non-joiners so common keyboard/character variations still match.
_TRIGGER_RE = re.compile(
    r"^(persona|پ[\u200c\u0640\u064b-\u065f]*ر[\u200c\u0640\u064b-\u065f]*"
    r"س[\u200c\u0640\u064b-\u065f]*و[\u200c\u0640\u064b-\u065f]*"
    r"ن[\u200c\u0640\u064b-\u065f]*ا)(?=$|[\s,.;:!?،؛؟…])",
    re.IGNORECASE,
)
_AFTER_TRIGGER_SEPARATORS = " \t\r\n\v\f\u00a0,.;:!?،؛؟…"
_TELEGRAM_MENTION_RE = re.compile(r"^@([A-Za-z][A-Za-z0-9_]{2,31})(?=$|[\s,.;:!?،؛؟…])")
_ANY_MENTION_RE = re.compile(r"(?<!\w)@([A-Za-z][A-Za-z0-9_]{2,31})(?!\w)")

# Local help is answered even when the LLM is unavailable.
_LOCAL_HELP = {"help", "راهنما", "کمک", "?"}

_DIACRITICS_RE = re.compile(r"[\u0640\u064b-\u065f\u0670\u06d6-\u06ed]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_WS_RE = re.compile(r"\s+")
_ARABIC_FOLD = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ئ": "ی",
        "ك": "ک",
        "ة": "ه",
        "ۀ": "ه",
        "ؤ": "و",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "؟": "?",
        "،": ",",
        "’": "'",
        "‘": "'",
        "`": "'",
    }
)

# --- Strategic opinion-request phrasing (normalized, lower-case) ------------
# English patterns are anchored at the start and allow a short trailing
# qualifier such as "on this", "about the discussion", "here".
_EN_OPINION_PATTERNS = (
    re.compile(
        r"^(?:so\s+)?(?:what(?:'s|s)?|what\s+is)\s+your\s+"
        r"(?:opinion|view|take|thoughts?|perspective)\b.*$"
    ),
    re.compile(r"^(?:what\s+do\s+you\s+think|what\s+do\s+ya\s+think)\b.*$"),
    re.compile(r"^(?:what\s+are\s+your\s+thoughts|your\s+thoughts|your\s+opinion|your\s+take)\b.*$"),
    re.compile(r"^(?:do\s+you\s+agree|what(?:'s|s)?\s+your\s+view|how\s+do\s+you\s+see\s+it)\b.*$"),
    re.compile(r"^(?:any\s+thoughts|thoughts)\s*\??$"),
    re.compile(r"^(?:opinion|view|take)\s*\??$"),
)

# Persian patterns after normalization (ZWNJ removed, Arabic letters folded,
# punctuation normalized).
_FA_OPINION_PATTERNS = (
    re.compile(
        r"^(?:خب\s+)?(?:نظرت|نظر\s+شما|نظرتون)\s*"
        r"(?:درباره\s*.+|در\s*مورد\s*.+|راجع\s*به\s*.+|در\s*این\s*باره\s*)?"
        r"(?:چیه|چی\s+هست|چیست|چی)\s*\??$"
    ),
    re.compile(r"^(?:تو\s+)?چی\s+فکر\s*می\s*کنی\b.*$"),
    re.compile(r"^(?:به\s+نظرت|به\s+نظر\s+شما)\b.*$"),
    re.compile(r"^(?:نظرتو|نظر\s+خودت)\s*(?:بگو|چیه|چیست)\b.*$"),
)

_OPINION_FILLER_WORDS = {
    "persona", "پرسونا", "what", "is", "your", "the", "about", "on", "this",
    "that", "it", "here", "do", "you", "think", "opinion", "view", "take",
    "thoughts", "please", "persona,", "persona?", "نظرت", "چیه", "چی",
    "فکر", "میکنی", "می", "کنی", "تو", "درباره", "در", "مورد", "راجع",
    "به", "باره", "این", "اون", "آن", "لطفا", "لطفاً",
}
_OPINION_SEARCH_STOPWORDS = _OPINION_FILLER_WORDS | {
    "and", "or", "of", "to", "in", "a", "an", "for", "with", "am", "are",
    "was", "were", "be", "have", "has", "had", "me", "my", "we", "our",
    "they", "them", "their", "from", "at", "by", "as", "if", "then", "so",
    "but", "not", "can", "could", "would", "should", "will", "just", "very",
    "چه", "چی", "را", "و", "یا", "هم", "یک", "من", "ما", "شما", "او",
    "آنها", "است", "بود", "شد", "از", "با", "که", "برای",
}


@dataclass(frozen=True)
class Trigger:
    word: str  # matched trigger, as typed
    remainder: str  # command text after the trigger/separators
    reply_language: str  # "fa" or "en"
    is_opinion: bool = False
    had_question_mark: bool = False
    used_mention: bool = False

    @property
    def is_local_help(self) -> bool:
        if self.is_opinion:
            return False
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


def detects_persian(text: str) -> bool:
    return _contains_persian(text)


def detect_reply_language(remainder: str, trigger_word: str) -> str:
    """Persian if the command text contains Persian letters; English if it
    contains Latin letters; if it is only digits/emoji, follow the trigger."""
    if _contains_persian(remainder):
        return "fa"
    if _contains_latin(remainder):
        return "en"
    return "fa" if _contains_persian(trigger_word) else "en"


def normalize_trigger_text(text: Optional[str]) -> str:
    """Normalize case, whitespace, bidi marks and common Persian variants.

    Punctuation and question marks are preserved (Arabic ?/، become ASCII
    ?/,) so the opinion patterns can inspect sentence shape.  The original
    text is never mutated; callers use this only for matching.
    """
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", str(text))
    value = _DIACRITICS_RE.sub("", value)
    value = _ZERO_WIDTH_RE.sub("", value)
    # Bidi controls/other format chars are not part of the visible text.
    value = "".join(ch for ch in value if unicodedata.category(ch) != "Cf")
    value = value.casefold().translate(_ARABIC_FOLD)
    value = "".join(" " if ch.isspace() else ch for ch in value)
    value = _WS_RE.sub(" ", value).strip()
    # Drop spacing before punctuation: "what ?" -> "what?"
    value = re.sub(r"\s+([,.;:!?])", r"\1", value)
    return value


def _configured_bot_username(bot_username: Optional[str]) -> str:
    if bot_username is None:
        try:
            from config import settings

            bot_username = settings.bot_username
        except Exception:
            bot_username = ""
    return str(bot_username or "").strip().lstrip("@").casefold()


def _mention_matches(text: str, username: str) -> Optional[str]:
    match = _TELEGRAM_MENTION_RE.match(text)
    if match is None or not username:
        return None
    if match.group(1).casefold() != username:
        return None
    return match.group(0)


def _strip_configured_mentions(text: str, username: str) -> str:
    """Remove mentions of the configured bot from text (not other users)."""
    if not username or "@" not in text:
        return text

    def _replace(match: re.Match) -> str:
        return " " if match.group(1).casefold() == username else match.group(0)

    return _WS_RE.sub(" ", _ANY_MENTION_RE.sub(_replace, text)).strip()


def is_opinion_request(
    remainder: str,
    *,
    had_question_mark: bool = False,
    trigger_word: str = "",
    bot_username: Optional[str] = None,
) -> bool:
    """Return True when the message is a Persona opinion invocation."""
    username = _configured_bot_username(bot_username)
    cleaned_original = _strip_configured_mentions(remainder or "", username)
    # Remove leading separators left over after the trigger word.
    cleaned_original = cleaned_original.strip(_AFTER_TRIGGER_SEPARATORS).strip()
    norm = normalize_trigger_text(cleaned_original)

    if not norm:
        return bool(had_question_mark)
    if norm == "?":
        return True

    # A short opinion question without a question mark is still a question
    # when it starts with a recognized opinion phrase.  We strip trailing
    # punctuation for matching and keep it optional in every pattern.
    candidate = norm.strip()
    if any(pattern.match(candidate) for pattern in _EN_OPINION_PATTERNS):
        return True
    if any(pattern.match(candidate) for pattern in _FA_OPINION_PATTERNS):
        return True
    return False


def opinion_search_terms(text: Optional[str], *, bot_username: Optional[str] = None) -> list[str]:
    """Extract lightweight content words from an opinion trigger.

    Used by ``get_discussion_context`` to find topic-related archived messages
    when the trigger is not a Telegram reply.  Pure tokenization, no LLM.
    """
    username = _configured_bot_username(bot_username)
    value = _strip_configured_mentions(text or "", username)
    value = normalize_trigger_text(value)
    # Remove the trigger word / mention tokens before splitting.
    value = re.sub(r"@[a-z][a-z0-9_]+", " ", value)
    value = re.sub(r"\bpersona\b", " ", value)
    value = re.sub(r"پرسونا", " ", value)
    # Strip punctuation into spaces.
    value = re.sub(r"[^0-9a-z\u0600-\u06ff]+", " ", value)
    terms: list[str] = []
    for token in value.split():
        if len(token) < 2 or token in _OPINION_SEARCH_STOPWORDS:
            continue
        if token not in terms:
            terms.append(token)
        if len(terms) >= 8:
            break
    return terms


def parse_trigger(
    text: Optional[str],
    *,
    bot_username: Optional[str] = None,
) -> Optional[Trigger]:
    """Return trigger + remainder, or None when this is not a command."""
    if not text:
        return None
    stripped = _LEADING_RE.sub("", text, count=1)
    # Slash commands belong to other handlers and must never trigger Persona.
    if stripped.startswith("/"):
        return None

    username = _configured_bot_username(bot_username)
    used_mention = False
    mention = _mention_matches(stripped, username)
    tail: str
    word: str
    if mention is not None:
        used_mention = True
        word = mention
        tail = stripped[len(mention) :]
        # A slash command addressed after a mention is still another command.
        if tail.lstrip(_AFTER_TRIGGER_SEPARATORS).startswith("/"):
            return None
        # Require a separator/end after a mention unless punctuation such as
        # "?" is attached ("@bot?").
        if tail and tail[0] not in _AFTER_TRIGGER_SEPARATORS:
            return None
    else:
        match = _TRIGGER_RE.match(stripped)
        if match is None:
            return None
        word = match.group(1)
        tail = stripped[match.end() :]

    had_question_mark = ("?" in tail) or ("؟" in tail)
    rest = tail.lstrip(_AFTER_TRIGGER_SEPARATORS)
    if rest.startswith("/"):
        return None
    remainder = rest.strip()
    opinion = is_opinion_request(
        remainder,
        had_question_mark=had_question_mark,
        trigger_word=word,
        bot_username=username,
    )
    language_source = remainder
    if not language_source and used_mention:
        language_source = stripped
    return Trigger(
        word=word,
        remainder=remainder,
        reply_language=detect_reply_language(
            language_source, word
        ),
        is_opinion=opinion,
        had_question_mark=had_question_mark,
        used_mention=used_mention,
    )


def is_opinion_trigger(
    text: Optional[str], *, bot_username: Optional[str] = None
) -> bool:
    trigger = parse_trigger(text, bot_username=bot_username)
    return bool(trigger is not None and trigger.is_opinion)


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
