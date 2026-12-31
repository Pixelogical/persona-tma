"""Cheap, deterministic detection of in-place topic edit instructions.

This gate runs only when a user replies to a bot-owned topic message. Ordinary
comments, ratings and hashtag replies must never reach the editor, so the
patterns require an explicit edit verb/request frame rather than asking an LLM
to classify every group message.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from bot.group_commands.trigger import (
    detects_persian,
    normalize_trigger_text,
    parse_trigger,
)


@dataclass(frozen=True)
class TopicEditIntent:
    instruction: str
    language: str


_EN_EDIT_RE = re.compile(
    r"\b(?:edit|change|replace|rewrite|reword|modify|update|remove|delete|"
    r"drop|add|insert|fix|correct|shorten|trim|expand|extend)\b"
)
_EN_MAKE_RE = re.compile(
    r"\bmake\b.{0,80}\b(?:shorter|longer|clearer|simpler|more|less|better|"
    r"different|formal|casual|specific)\b"
)
_EN_NEGATED_RE = re.compile(r"\b(?:don't|do\s+not|never|without)\s+(?:change|edit|touch|modify|remove|delete|add)\b")

# normalize_trigger_text removes ZWNJ/diacritics and folds Arabic variants.
_FA_EDIT_RE = re.compile(
    r"(?:"
    r"(?:ویرایش|تغییر|عوض|جایگزین|حذف|پاک|اضافه|اصلاح|درست|بازنویسی|"
    r"کوتاه|خلاصه|کامل|بلندتر|ساده)[^\n]{0,18}?"
    r"(?:کن|کنی|کنید|کنم|بکن|بکنی|بکنید|بکنم|بده|بدهی|بدهید|بدید)"
    r"|(?:دوباره\s+)?بنویس"
    r"|(?:یه|یک)\s+(?:سوال|سؤال|بخش|قسمت|جمله|خط)\s*(?:دیگه|جدید|دیگر)?\s*"
    r"(?:اضافه|کم|حذف)"
    r")"
)
_FA_NEGATED_RE = re.compile(
    r"(?:عوض|تغییر|حذف|ویرایش|اضافه|دست)[^\n]{0,4}?(?:نکن|نده|نزن|نکنی)"
)
_FA_WEAK_EDIT_RE = re.compile(r"(?:^|\s)ویرایش(?:\s|$)")


def detect_topic_edit_intent(text: str | None) -> TopicEditIntent | None:
    """Return the edit instruction when ``text`` clearly orders an edit."""
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw or raw.startswith("/"):
        return None
    trigger = parse_trigger(raw)
    if trigger is not None:
        instruction = trigger.remainder.strip()
        language = trigger.reply_language
    else:
        instruction = raw
        language = "fa" if detects_persian(raw) else "en"
    if not instruction:
        return None

    norm = normalize_trigger_text(instruction)
    if not norm:
        return None
    if language == "fa":
        if _FA_NEGATED_RE.search(norm):
            return None
        matched = bool(_FA_EDIT_RE.search(norm) or _FA_WEAK_EDIT_RE.search(norm))
    else:
        if _EN_NEGATED_RE.search(norm):
            return None
        matched = bool(_EN_EDIT_RE.search(norm) or _EN_MAKE_RE.search(norm))
    if not matched:
        return None
    return TopicEditIntent(instruction=instruction, language=language)


__all__ = ["TopicEditIntent", "detect_topic_edit_intent"]
