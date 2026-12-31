"""Deterministic on-demand topic-request intent detection.

Handles Persian and English requests such as:
- پرسونا یه موضوع بده
- پرسونا موضوعو عوض کن
- پرسونا یه موضوع در مورد mbti بده
- پرسونا یه موضوع جنسیتی کوتاه بگو
- Persona, give us a topic about psychology.

Detection is pattern-based and cheap; ordinary messages merely mentioning
«موضوع» (for example "این موضوع جالبه") do not match.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from bot.group_commands.trigger import (
    detects_persian,
    normalize_trigger_text,
)


@dataclass(frozen=True)
class TopicIntent:
    kind: str  # "general" | "change" | "subject"
    requested_topic: str = ""
    additional_instructions: str = ""
    language: str = "fa"

    def __bool__(self) -> bool:  # always true when constructed
        return True


_PREFIX_RE = re.compile(
    r"^(?:@[A-Za-z][A-Za-z0-9_]{2,31}\s*[,،:;!\-\s]*|"
    r"(?:persona|پرسونا)\s*(?:[,،:;!\-\s]+|$))",
    re.IGNORECASE,
)

_PERSIAN_SUBJECT_CONNECTOR_RE = re.compile(
    r"(?:در\s*مورد|درباره|در\s*باره|راجع\s*به|برای)\s+(?P<subject>.+)$"
)
_PERSIAN_TOPIC_DESC_RE = re.compile(
    r"^(?:لطفا\s+)?(?:یه|یک)?\s*(?:موضوع|تاپیک)\s+(?P<desc>.+?)\s*"
    r"(?:بده|بگو|بذار|بساز|پیشنهاد\s+بده|بفرست)(?:\s+لطفا)?$"
)
_PERSIAN_GENERAL_RE = re.compile(
    r"^(?:لطفا\s+)?(?:یه|یک)?\s*(?:موضوع|تاپیک)"
    r"(?:\s+(?:جدید|تازه|جالب|خوب|دیگه|دیگر|متفاوت|کوتاه|بلند|مفصل))?"
    r"\s*(?:بده|بگو|بذار|بساز|پیشنهاد\s+بده|بفرست)(?:\s+لطفا)?$"
)
_PERSIAN_CHANGE_RE = re.compile(
    r"^(?:لطفا\s+)?(?:"
    r"(?:موضوع|بحث|تاپیک)\s*(?:و|رو|را|و\s*رو|و\s*را)?\s*(?:عوض|تغییر)\s*(?:کن|بده|بکن)"
    r"|(?:یه|یک)\s*(?:موضوع|تاپیک)\s*(?:دیگه|دیگر|متفاوت)\s*(?:بده|بگو|بذار|بساز|بفرست)"
    r"|(?:موضوع|تاپیک)\s*(?:دیگه|دیگر|متفاوت)\s*(?:بده|بگو|بذار|بساز|بفرست)"
    r")(?:\s+لطفا)?$"
)

_EN_TOPIC_SUBJECT_RE = re.compile(
    r"^(?:please\s+)?(?:(?:give|send|share)\s+(?:us|me)?\s+)?"
    r"(?:(?:a|one)\s+)?"
    r"(?:(?:short|brief|detailed|long|controversial|introspective|philosophical|funny|serious|simple|casual|new)\s+)*"
    r"topic\s+(?:about|on|regarding|related\s+to|in\s+the\s+field\s+of)\s+"
    r"(?P<subject>.+?)(?:\s+please)?$"
)
_EN_GENERAL_RE = re.compile(
    r"^(?:please\s+)?(?:(?:give|send|share)\s+(?:us|me)?\s+)?"
    r"(?:(?:a|one)\s+)?"
    r"(?:(?:short|brief|detailed|long|controversial|introspective|philosophical|funny|serious|simple|casual|new)\s+)*"
    r"topic(?:\s+please)?$"
)
_EN_CHANGE_RE = re.compile(
    r"^(?:please\s+)?(?:"
    r"(?:change|switch|rotate)\s+(?:the\s+|this\s+|our\s+)?topic(?:\s+please)?"
    r"|(?:give|send|share)\s+(?:us|me)?\s+(?:another|a\s+different|different)\s+topic(?:\s+please)?"
    r"|(?:another|a\s+different|different)\s+topic(?:\s+please)?"
    r")$"
)

_VERB_TRAILING_RE = re.compile(
    r"\s+(?:بده|بگو|بذار|بساز|پیشنهاد\s+بده|بفرست|کن|بکن|please)$"
)

# Constraint phrases mapped to concise prompt instructions.
_CONSTRAINTS = (
    ("length: short", re.compile(r"(?<!\w)(?:کوتاه|خلاصه|کوتاهتر|short|brief|concise)(?!\w)")),
    ("length: detailed", re.compile(r"(?<!\w)(?:بلند|مفصل|طولانی|جزئی|detailed|long|in\s+detail)(?!\w)")),
    ("style: controversial", re.compile(r"(?<!\w)(?:جنجالی|مناقشه\s*برانگیز|controversial)(?!\w)")),
    ("style: introspective", re.compile(r"(?<!\w)(?:درون\s*نگرانه|درونگرایانه|introspective|self\s*reflective)(?!\w)")),
    ("style: philosophical", re.compile(r"(?<!\w)(?:فلسفی|philosophical)(?!\w)")),
    ("style: humorous", re.compile(r"(?<!\w)(?:طنز|خنده\s*دار|humorous|funny)(?!\w)")),
    ("style: serious", re.compile(r"(?<!\w)(?:جدی|serious)(?!\w)")),
    ("style: simple", re.compile(r"(?<!\w)(?:ساده|روان|simple)(?!\w)")),
    ("style: casual", re.compile(r"(?<!\w)(?:غیررسمی|خودمانی|casual)(?!\w)")),
)
_CONSTRAINT_STRIP_RE = re.compile(
    r"(?<!\w)(?:کوتاه|خلاصه|کوتاهتر|بلند|مفصل|طولانی|جزئی|جنجالی|"
    r"مناقشه\s*برانگیز|درون\s*نگرانه|درونگرایانه|فلسفی|طنز|خنده\s*دار|"
    r"جدی|ساده|روان|غیررسمی|خودمانی|جدید|تازه|دیگه|دیگر|متفاوت|جالب|خوب|"
    r"short|brief|concise|detailed|long|controversial|introspective|"
    r"self\s*reflective|philosophical|humorous|funny|serious|simple|casual|"
    r"new|different|another)(?!\w)"
)
_SUBJECT_JOINERS_RE = re.compile(
    r"^(?:در\s*مورد|درباره|در\s*باره|راجع\s*به|برای|about|on|regarding|"
    r"related\s*to|in\s+the\s+field\s+of)\s+"
)


def _strip_persona_prefix(text: str) -> str:
    raw = re.sub(r"^[\s\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]+", "", text or "")
    m = _PREFIX_RE.match(raw)
    if m:
        raw = raw[m.end() :]
    return raw.strip()


def _extract_constraints(norm: str) -> str:
    found = []
    for label, pattern in _CONSTRAINTS:
        if pattern.search(norm) and label not in found:
            found.append(label)
    return "; ".join(found)


def _clean_subject(raw: str) -> str:
    value = normalize_trigger_text(raw)
    value = _VERB_TRAILING_RE.sub("", value).strip()
    value = re.sub(r"^(?:یه|یک)\s+(?:موضوع|تاپیک)\s+", "", value)
    value = re.sub(r"\s+(?:یه|یک)\s+(?:موضوع|تاپیک)$", "", value)
    value = _SUBJECT_JOINERS_RE.sub("", value).strip()
    value = _CONSTRAINT_STRIP_RE.sub(" ", value)
    value = re.sub(r"\b(?:topic|موضوع|تاپیک)\b", " ", value)
    value = re.sub(r"[^\w\u0600-\u06FF\s\-]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" -_,.")
    return value[:120]


def detect_topic_intent(text: Optional[str]) -> Optional[TopicIntent]:
    """Detect a general/change/subject-specific topic request.

    ``text`` may be a standalone message or the remainder after a Persona
    trigger (a leading Persona prefix is also tolerated).
    """
    if not text or not isinstance(text, str):
        return None
    original = _strip_persona_prefix(text)
    if not original:
        return None
    # Reject slash commands / other bot commands.
    if original.startswith("/"):
        return None
    norm = normalize_trigger_text(original)
    norm = norm.strip()
    # Drop trailing sentence punctuation (keep letters/digits inside subject).
    norm = re.sub(r"[.?!؟…]+$", "", norm).strip()
    if not norm:
        return None

    language = "fa" if detects_persian(original) else "en"
    has_persian_topic = bool(re.search(r"(?:موضوع|تاپیک|بحث)", norm))
    has_english_topic = bool(re.search(r"\btopic\b", norm))
    if not (has_persian_topic or has_english_topic):
        return None

    change = bool(_PERSIAN_CHANGE_RE.match(norm) or _EN_CHANGE_RE.match(norm))
    constraints = _extract_constraints(norm)

    subject = ""
    if has_persian_topic:
        # "درباره روابط یه موضوع بده" / "یه موضوع در مورد mbti بده"
        connector = _PERSIAN_SUBJECT_CONNECTOR_RE.search(norm)
        if connector is not None:
            candidate = connector.group("subject")
            # Keep only if a request verb or topic-request frame exists.
            if re.search(r"(?:موضوع|تاپیک)", norm) and (
                re.search(r"(?:بده|بگو|بذار|بساز|پیشنهاد\s+بده|بفرست)", norm)
                or change
            ):
                # Stop at a request verb / repeated topic phrase.
                candidate = re.split(
                    r"\s+(?:بده|بگو|بذار|بساز|پیشنهاد\s+بده|بفرست|عوض|تغییر|کن|بکن)\b",
                    candidate,
                    maxsplit=1,
                )[0]
                subject = _clean_subject(candidate)
        if not subject:
            desc_match = _PERSIAN_TOPIC_DESC_RE.match(norm)
            if desc_match:
                subject = _clean_subject(desc_match.group("desc"))

    if has_english_topic:
        en_subject = _EN_TOPIC_SUBJECT_RE.match(norm)
        if en_subject:
            subject = _clean_subject(en_subject.group("subject"))
        elif not subject:
            # "give us a short topic about psychology" handled above; also
            # tolerate "give us a topic: psychology".
            m = re.match(
                r"^(?:please\s+)?(?:(?:give|send|share)\s+(?:us|me)?\s+)?"
                r"(?:(?:a|one)\s+)?(?:(?:short|brief|detailed|long|controversial|"
                r"introspective|philosophical|funny|serious|simple|casual)\s+)*"
                r"topic\s*[:\-]\s*(?P<subject>.+)$",
                norm,
            )
            if m:
                subject = _clean_subject(m.group("subject"))

    # General request recognition. A subject request is only valid if it also
    # contains a request frame (verb/topic phrase), avoiding ordinary sentences.
    general = bool(
        _PERSIAN_GENERAL_RE.match(norm)
        or _EN_GENERAL_RE.match(norm)
        or re.match(
            r"^(?:لطفا\s+)?(?:یه|یک)?\s*(?:موضوع|تاپیک)\s*(?:جدید|تازه|جالب|خوب)?\s*"
            r"(?:بده|بگو|بذار|بساز|پیشنهاد\s+بده|بفرست)$",
            norm,
        )
    )

    # Subject-specific request frames like "درباره X یه موضوع بده" end in a
    # request verb but do not necessarily match general pattern above.
    if subject:
        if change:
            return TopicIntent(
                kind="change",
                requested_topic=subject,
                additional_instructions=constraints,
                language=language,
            )
        return TopicIntent(
            kind="subject",
            requested_topic=subject,
            additional_instructions=constraints,
            language=language,
        )
    if change:
        return TopicIntent(
            kind="change",
            requested_topic="",
            additional_instructions=constraints,
            language=language,
        )
    if general:
        return TopicIntent(
            kind="general",
            requested_topic="",
            additional_instructions=constraints,
            language=language,
        )
    return None


__all__ = ["TopicIntent", "detect_topic_intent"]
