"""Topic generation core: history, adaptive prompt, LLM call and validation.

This module deliberately does not send Telegram messages. Publishing/pinning
and scheduling live in ``bot.topic_scheduler`` so generation stays separate
from Telegram message handling.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from assistant_tools.common import datetime_to_iso
from assistant_tools.textnorm import normalize_text
from config import BASE_DIR, settings
from database import SessionLocal
from models import Topic, TopicRating, chat_id_variants
from system_prompt import SystemPromptError, compose_system_prompt

log = logging.getLogger("persona.topics")

TOPIC_SOURCES = {"scheduled", "user_requested"}
MAX_GENERATION_ATTEMPTS = 3
SIMILARITY_THRESHOLD = 0.55
MAX_TOPIC_CONTENT_CHARS = 3500
MAX_TOPIC_TITLE_CHARS = 300
DEFAULT_TOPIC_RATING = 3

_DIGITS_TABLE = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_TOPIC_RATING_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:[.٫]\d+)?|[.٫]\d+)$")


def normalize_topic_rating(value: Any) -> int:
    """Round any finite number and clamp it to the 1..5 topic rating scale."""
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid topic rating")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"invalid topic rating: {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"invalid topic rating: {value!r}")
    rounded = int(number.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(1, min(5, rounded))


def parse_topic_rating_number(text: Optional[str]) -> Optional[int]:
    """Parse a standalone English/Persian number into a rounded 1..5 rating."""
    if text is None:
        return None
    cleaned = str(text).replace("\u200c", "").strip().translate(_DIGITS_TABLE)
    if not _TOPIC_RATING_NUMBER_RE.match(cleaned):
        return None
    try:
        return normalize_topic_rating(cleaned.replace("٫", "."))
    except ValueError:
        return None

_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "you", "are", "but", "not",
    "have", "was", "were", "from", "they", "what", "your", "about", "there",
    "will", "would", "could", "should", "can", "may", "might", "into", "than",
    "then", "them", "their", "our", "out", "all", "any", "how", "why", "who",
    "when", "where", "which", "discussion", "topic", "question", "think",
    "people", "person", "someone", "something", "really", "just", "very",
    "این", "آن", "برای", "که", "را", "با", "از", "به", "در", "و", "یا", "هم",
    "یک", "من", "تو", "او", "ما", "شما", "آنها", "است", "بود", "شد", "می",
    "شود", "کند", "کرد", "درباره", "مورد", "موضوع", "بحث", "گفتگو", "چرا",
    "چگونه", "چه", "چی", "اگر", "اما", "ولی", "همه", "بعضی", "خیلی", "بیشتر",
}


class TopicError(RuntimeError):
    """Base topic generation/DB error."""


class TopicGenerationError(TopicError):
    """LLM call or generation workflow failed."""


class TopicValidationError(TopicGenerationError):
    """Structured LLM output was invalid or missing required fields."""


class TopicOutputRejected(TopicGenerationError):
    """Output was valid JSON but rejected (for example too similar)."""


def _utcnow() -> datetime:
    return datetime.utcnow()


def _to_utc_naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _session_scope(db: Optional[Session]):
    if db is not None:
        return db, False
    return SessionLocal(), True


def topic_to_dict(
    row: Topic,
    *,
    rating: Optional[float] = None,
    rating_count: Optional[int] = None,
) -> Dict[str, Any]:
    resolved_rating = row.rating if rating is None else rating
    resolved_count = row.rating_count if rating_count is None else rating_count
    return {
        "id": row.id,
        "title": row.title,
        "content": row.content,
        "category": row.category,
        "source": row.source,
        "requested_by_user_id": row.requested_by_user_id,
        "requested_subject": getattr(row, "requested_subject", None),
        "request_instructions": getattr(row, "request_instructions", None),
        "change_requested": bool(getattr(row, "change_requested", False)),
        "chat_id": row.chat_id,
        "telegram_message_id": row.telegram_message_id,
        "created_at": datetime_to_iso(row.created_at),
        "published_at": datetime_to_iso(row.published_at),
        "pinned_at": datetime_to_iso(row.pinned_at),
        "status": row.status,
        "scheduled_date": row.scheduled_date,
        "generation_attempts": row.generation_attempts,
        "publish_attempts": row.publish_attempts,
        "pin_attempts": row.pin_attempts,
        "generation_error": row.generation_error,
        "publish_error": row.publish_error,
        "pin_error": row.pin_error,
        "edit_version": int(getattr(row, "edit_version", 0) or 0),
        "rating": round(float(resolved_rating), 2),
        "rating_count": int(resolved_count or 0),
        "updated_at": datetime_to_iso(row.updated_at),
    }


def _topic_ratings_map(
    session: Session, topic_ids: Sequence[int]
) -> Dict[int, Tuple[float, int]]:
    ids = [int(tid) for tid in topic_ids if tid is not None]
    if not ids:
        return {}
    rows = session.execute(
        select(
            TopicRating.topic_id,
            func.avg(TopicRating.value),
            func.count(TopicRating.id),
        )
        .where(TopicRating.topic_id.in_(ids))
        .group_by(TopicRating.topic_id)
    ).all()
    return {
        int(topic_id): (round(float(avg), 2), int(count))
        for topic_id, avg, count in rows
    }


# ---------------------------------------------------------------------------
# Prompt template and history
# ---------------------------------------------------------------------------

def load_topic_prompt_template() -> str:
    """Load the configurable prompt template from settings or file.

    ``TOPIC_GENERATION_PROMPT`` may contain the template itself, or a path to
    a template file. When empty, ``TOPIC_GENERATION_PROMPT_FILE`` is used.
    """
    inline = str(getattr(settings, "topic_generation_prompt", "") or "").strip()
    if inline:
        if "\n" not in inline and len(inline) < 300:
            candidate = Path(inline).expanduser()
            if not candidate.is_absolute():
                candidate = BASE_DIR / candidate
            if candidate.is_file():
                try:
                    return candidate.read_text(encoding="utf-8")
                except OSError:
                    log.warning("could not read TOPIC_GENERATION_PROMPT file %s", candidate)
        return inline

    configured = str(
        getattr(settings, "topic_generation_prompt_file", "prompts/topic_generation.txt")
        or "prompts/topic_generation.txt"
    ).strip()
    path = Path(configured).expanduser()
    if not path.is_absolute():
        path = BASE_DIR / path
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:
        log.warning("could not read topic prompt file %s", path)
    # Safe minimal fallback only; the dedicated prompt file is the real default.
    return (
        "Generate {{NUMBER}} original discussion topic(s) for a Telegram group.\n"
        "Requested subject: {{REQUESTED_TOPIC}}\n"
        "Additional instructions: {{ADDITIONAL_INSTRUCTIONS}}\n"
        "Avoid repeating these previous topics:\n{{PREVIOUS_TOPICS}}\n"
        'Return only JSON: {"topics":[{"title":"...","content":"...","category":"..."}]}'
    )


def _format_topic_rating(topic: Dict[str, Any]) -> str:
    try:
        rating = float(topic.get("rating", DEFAULT_TOPIC_RATING))
    except (TypeError, ValueError):
        rating = float(DEFAULT_TOPIC_RATING)
    rating = max(1.0, min(5.0, rating))
    rendered = f"{rating:.2f}".rstrip("0").rstrip(".")
    try:
        count = int(topic.get("rating_count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        return f"{rendered}/5 (default, no user ratings yet)"
    noun = "rating" if count == 1 else "ratings"
    return f"{rendered}/5 ({count} user {noun})"


def format_topic_history(history: Sequence[Dict[str, Any]]) -> str:
    """Render previous topics as a clearly identifiable structured section."""
    if not history:
        return "(no previous topics have been generated yet)"
    blocks: List[str] = []
    for index, topic in enumerate(history, start=1):
        title = str(topic.get("title") or "").strip()
        content = str(topic.get("content") or "").strip()
        category = str(topic.get("category") or "").strip() or "uncategorized"
        topic_id = topic.get("id")
        header = f"=== PREVIOUS TOPIC {index} ==="
        if topic_id is not None:
            header += f" (id={topic_id})"
        blocks.append(
            f"{header}\nTitle: {title}\nCategory: {category}\n"
            f"User rating: {_format_topic_rating(topic)}\n"
            f"Content:\n{content}"
        )
    return "\n\n".join(blocks)


def render_topic_prompt(
    template: str,
    *,
    number: int = 1,
    requested_topic: str = "",
    previous_topics: Any = "",
    additional_instructions: str = "",
) -> str:
    """Populate the adaptive prompt placeholders."""
    if isinstance(previous_topics, (list, tuple)):
        history_text = format_topic_history(previous_topics)
    elif isinstance(previous_topics, dict):
        history_text = format_topic_history([previous_topics])
    else:
        history_text = str(previous_topics or "")
    rendered = str(template or "")
    replacements = {
        "{{NUMBER}}": str(max(1, int(number or 1))),
        "{{REQUESTED_TOPIC}}": str(requested_topic or "").strip(),
        "{{PREVIOUS_TOPICS}}": history_text,
        "{{ADDITIONAL_INSTRUCTIONS}}": str(additional_instructions or "").strip(),
    }
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    return rendered


def _select_diverse_history(
    rows: List[Topic], limit: int
) -> List[Topic]:
    """Prefer recent topics but keep some older diversity when history is large."""
    if limit <= 0 or not rows:
        return []
    if len(rows) <= limit:
        return list(rows)
    older_budget = limit // 5 if limit >= 5 else 0
    recent_budget = limit - older_budget
    selected = list(rows[:recent_budget])
    if older_budget > 0:
        older_pool = rows[recent_budget:]
        if older_pool:
            count = min(older_budget, len(older_pool))
            step = len(older_pool) / float(count)
            indices = sorted(
                {min(len(older_pool) - 1, int(i * step + step / 2.0)) for i in range(count)}
            )
            selected.extend(older_pool[idx] for idx in indices)
    # Ensure deterministic newest-first ordering after combining blocks.
    selected.sort(
        key=lambda r: (r.created_at or datetime.min, r.id or 0), reverse=True
    )
    return selected[:limit]


def get_topic_history(
    max_history: Optional[int] = None,
    *,
    db: Optional[Session] = None,
) -> List[Dict[str, Any]]:
    """Return previously generated topics (newest first) for anti-repetition."""
    raw_limit = (
        max_history
        if max_history is not None
        else getattr(settings, "topic_generation_max_history", 200)
    )
    try:
        limit = max(1, min(int(raw_limit or 200), 1000))
    except (TypeError, ValueError, OverflowError):
        limit = 200
    session, owned = _session_scope(db)
    try:
        rows = list(
            session.scalars(
                select(Topic)
                .where(
                    Topic.title.is_not(None),
                    Topic.content.is_not(None),
                    Topic.content != "",
                    Topic.status.not_in(
                        ["pending", "generating", "generation_failed"]
                    ),
                )
                .order_by(Topic.created_at.desc(), Topic.id.desc())
            ).all()
        )
        selected = _select_diverse_history(rows, limit)
        ratings = _topic_ratings_map(session, [row.id for row in selected])
        result: List[Dict[str, Any]] = []
        for row in selected:
            if row.id in ratings:
                avg, count = ratings[row.id]
                result.append(topic_to_dict(row, rating=avg, rating_count=count))
            else:
                result.append(
                    topic_to_dict(
                        row,
                        rating=float(DEFAULT_TOPIC_RATING),
                        rating_count=0,
                    )
                )
        return result
    finally:
        if owned:
            session.close()


# ---------------------------------------------------------------------------
# Lightweight lexical/semantic similarity without new dependencies
# ---------------------------------------------------------------------------

def _topic_terms(value: Any) -> Tuple[set, set]:
    if isinstance(value, dict):
        raw = f"{value.get('title') or ''} {value.get('content') or ''}"
    else:
        raw = str(value or "")
    norm = normalize_text(raw)
    words = [w for w in norm.split() if len(w) >= 3 and w not in _STOPWORDS]
    unigrams = set(words)
    bigrams = {f"{a}_{b}" for a, b in zip(words, words[1:])}
    return unigrams, bigrams


def topic_similarity(first: Any, second: Any) -> float:
    """Approximate idea similarity using normalized token/bigram overlap.

    This is intentionally lightweight (no external embedding service); it
    catches repeated ideas and near-paraphrases while ignoring broad shared
    category words in otherwise different content.
    """
    uni_a, bi_a = _topic_terms(first)
    uni_b, bi_b = _topic_terms(second)
    if not uni_a or not uni_b:
        return 0.0
    inter = len(uni_a & uni_b)
    union = len(uni_a | uni_b)
    jaccard = inter / union if union else 0.0
    containment = inter / min(len(uni_a), len(uni_b)) if min(len(uni_a), len(uni_b)) else 0.0
    bi_score = 0.0
    if bi_a and bi_b:
        bi_inter = len(bi_a & bi_b)
        bi_union = len(bi_a | bi_b)
        bi_score = bi_inter / bi_union if bi_union else 0.0
    return round(max(jaccard, 0.78 * containment, bi_score), 4)


def find_similar_topic(
    candidate: Any,
    history: Iterable[Dict[str, Any]],
    *,
    threshold: float = SIMILARITY_THRESHOLD,
) -> Optional[Tuple[Dict[str, Any], float]]:
    best: Optional[Tuple[Dict[str, Any], float]] = None
    for topic in history or []:
        score = topic_similarity(candidate, topic)
        if score >= threshold and (best is None or score > best[1]):
            best = (topic, score)
    return best


def is_similar_to_history(
    candidate: Any,
    history: Iterable[Dict[str, Any]],
    *,
    threshold: float = SIMILARITY_THRESHOLD,
) -> bool:
    return find_similar_topic(candidate, history, threshold=threshold) is not None


# ---------------------------------------------------------------------------
# Structured output parsing/validation and LLM call
# ---------------------------------------------------------------------------

def parse_topic_json(raw: Any) -> Dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        raise TopicValidationError("LLM returned an empty topic response")
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
            except json.JSONDecodeError as inner:
                raise TopicValidationError(
                    f"LLM response is not valid JSON: {inner.msg}"
                ) from exc
        else:
            raise TopicValidationError(
                f"LLM response is not valid JSON: {exc.msg}"
            ) from exc
    if not isinstance(parsed, dict):
        raise TopicValidationError("LLM topic response must be a JSON object")
    return parsed


def validate_generated_topics(
    data: Any,
    expected_count: int = 1,
) -> List[Dict[str, Any]]:
    """Validate topic JSON before saving/publishing. Never trusts the model."""
    if isinstance(data, str):
        data = parse_topic_json(data)
    if not isinstance(data, dict):
        raise TopicValidationError("Topic output must be a JSON object")
    expected = max(1, min(int(expected_count or 1), 5))
    topics = data.get("topics")
    if not isinstance(topics, list):
        raise TopicValidationError("Topic JSON must contain a 'topics' array")
    if len(topics) < expected:
        raise TopicValidationError(
            f"Expected {expected} topic(s), received {len(topics)}"
        )
    validated: List[Dict[str, Any]] = []
    for idx, item in enumerate(topics[:expected]):
        if not isinstance(item, dict):
            raise TopicValidationError(f"topics[{idx}] must be an object")
        title_raw = item.get("title")
        content_raw = item.get("content")
        if not isinstance(title_raw, str) or not title_raw.strip():
            raise TopicValidationError(f"topics[{idx}].title must be non-empty text")
        if not isinstance(content_raw, str) or not content_raw.strip():
            raise TopicValidationError(f"topics[{idx}].content must be non-empty text")
        title = re.sub(r"\s+", " ", title_raw).strip()
        content = content_raw.strip()
        if len(title) > MAX_TOPIC_TITLE_CHARS:
            raise TopicValidationError(
                f"topics[{idx}].title exceeds {MAX_TOPIC_TITLE_CHARS} characters"
            )
        if len(content) > MAX_TOPIC_CONTENT_CHARS:
            raise TopicValidationError(
                f"topics[{idx}].content exceeds {MAX_TOPIC_CONTENT_CHARS} characters"
            )
        category_raw = item.get("category")
        if category_raw is None:
            category = None
        elif isinstance(category_raw, str):
            category = re.sub(r"\s+", " ", category_raw).strip()[:100] or None
        else:
            raise TopicValidationError(
                f"topics[{idx}].category must be text or null"
            )
        validated.append(
            {
                "title": title,
                "content": content,
                "category": category,
            }
        )
    return validated


def _endpoint() -> str:
    return settings.group_commands_llm_base_url.rstrip("/") + "/chat/completions"


async def _call_topic_llm(
    rendered_prompt: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> str:
    api_key = settings.group_commands_llm_api_key.strip()
    if not api_key:
        raise TopicGenerationError("LLM API key is not configured")
    if not settings.group_commands_llm_base_url.strip():
        raise TopicGenerationError("LLM base URL is not configured")
    try:
        system_prompt = compose_system_prompt(rendered_prompt)
    except SystemPromptError as exc:
        raise TopicGenerationError(
            "Topic generation is temporarily unavailable"
        ) from exc
    payload = {
        "model": settings.group_commands_llm_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "Return only the requested JSON object."},
        ],
        "temperature": 0.8,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }
    timeout_value = float(
        getattr(settings, "topic_generation_llm_timeout", 60.0)
        or getattr(settings, "group_commands_llm_timeout", 30.0)
        or 30.0
    )
    timeout = httpx.Timeout(timeout_value, connect=min(5.0, timeout_value))
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    last_error = "LLM request failed"
    try:
        for attempt in range(2):
            try:
                response = await http.post(
                    _endpoint(),
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
            except httpx.TimeoutException as exc:
                raise TopicGenerationError("Topic LLM request timed out") from exc
            except httpx.HTTPError as exc:
                last_error = f"Topic LLM network error ({type(exc).__name__})"
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                raise TopicGenerationError(last_error) from exc
            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"Topic LLM HTTP {response.status_code}"
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                raise TopicGenerationError(last_error)
            if response.status_code < 200 or response.status_code >= 300:
                log.warning(
                    "topic LLM returned HTTP %s: %s",
                    response.status_code,
                    response.text[:200].replace("\n", " "),
                )
                raise TopicGenerationError(f"Topic LLM HTTP {response.status_code}")
            try:
                data = response.json()
                content = ((data.get("choices") or [{}])[0].get("message") or {}).get(
                    "content"
                )
            except Exception as exc:
                last_error = "malformed topic LLM response"
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                raise TopicGenerationError(last_error) from exc
            if not isinstance(content, str) or not content.strip():
                last_error = "empty topic LLM response"
                if attempt == 0:
                    await asyncio.sleep(0.4)
                    continue
                raise TopicGenerationError(last_error)
            return content
        raise TopicGenerationError(last_error)
    finally:
        if own_client:
            await http.aclose()


async def generate_topics(
    *,
    number: Optional[int] = None,
    requested_topic: str = "",
    additional_instructions: str = "",
    history: Optional[Sequence[Dict[str, Any]]] = None,
    max_history: Optional[int] = None,
    client: Optional[httpx.AsyncClient] = None,
    db: Optional[Session] = None,
) -> List[Dict[str, Any]]:
    """Generate validated, non-repetitive topic dicts through the configured LLM."""
    raw_number = (
        number
        if number is not None
        else getattr(settings, "topic_generation_default_count", 1)
    )
    try:
        count = max(1, min(int(raw_number or 1), 5))
    except (TypeError, ValueError, OverflowError):
        count = 1
    history_list = (
        list(history)
        if history is not None
        else get_topic_history(max_history=max_history, db=db)
    )
    template = load_topic_prompt_template()
    base_additional = str(additional_instructions or "").strip()
    feedback = ""
    last_rejection: Optional[str] = None
    attempts = 2
    for attempt in range(attempts):
        extra = "\n".join(part for part in (base_additional, feedback) if part)
        prompt = render_topic_prompt(
            template,
            number=count,
            requested_topic=requested_topic,
            previous_topics=history_list,
            additional_instructions=extra,
        )
        content = await _call_topic_llm(prompt, client=client)
        try:
            parsed = parse_topic_json(content)
            candidates = validate_generated_topics(parsed, expected_count=count)
            comparison = list(history_list)
            accepted: List[Dict[str, Any]] = []
            for candidate in candidates:
                similar = find_similar_topic(candidate, comparison)
                if similar is not None:
                    topic, score = similar
                    raise TopicOutputRejected(
                        "Generated topic is too similar to an existing topic "
                        f"(id={topic.get('id')}, similarity={score:.2f})"
                    )
                comparison.append(candidate)
                accepted.append(candidate)
            return accepted
        except TopicOutputRejected as exc:
            last_rejection = str(exc)
            if attempt + 1 < attempts:
                feedback = (
                    "Your previous output was rejected: "
                    f"{exc}. Generate a genuinely different idea, scenario and angle; "
                    "do not paraphrase previous topics."
                )
                continue
            raise TopicGenerationError(last_rejection) from exc
        except TopicValidationError as exc:
            last_rejection = str(exc)
            if attempt + 1 < attempts:
                feedback = (
                    f"Your previous output was invalid: {exc}. "
                    "Return only valid JSON matching the requested shape."
                )
                continue
            raise TopicGenerationError(last_rejection) from exc
    raise TopicGenerationError(last_rejection or "Could not generate a topic")


# ---------------------------------------------------------------------------
# Topic DB helpers
# ---------------------------------------------------------------------------

def create_topic_record(
    chat_id: int,
    *,
    source: str = "user_requested",
    requested_by_user_id: Optional[int] = None,
    scheduled_date: Optional[str] = None,
    status: str = "pending",
    title: Optional[str] = None,
    content: Optional[str] = None,
    category: Optional[str] = None,
    requested_subject: Optional[str] = None,
    request_instructions: Optional[str] = None,
    change_requested: bool = False,
    telegram_message_id: Optional[int] = None,
    published_at: Optional[datetime] = None,
    pinned_at: Optional[datetime] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    if source not in TOPIC_SOURCES:
        raise TopicError(f"Invalid topic source '{source}'")
    session, owned = _session_scope(db)
    try:
        row = Topic(
            title=title,
            content=content,
            category=category,
            source=source,
            requested_by_user_id=requested_by_user_id,
            requested_subject=requested_subject,
            request_instructions=request_instructions,
            change_requested=bool(change_requested),
            chat_id=int(chat_id),
            telegram_message_id=telegram_message_id,
            published_at=_to_utc_naive(published_at),
            pinned_at=_to_utc_naive(pinned_at),
            status=status,
            scheduled_date=scheduled_date,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return topic_to_dict(row)
    except Exception:
        session.rollback()
        raise
    finally:
        if owned:
            session.close()


def get_or_create_scheduled_topic(
    chat_id: int,
    scheduled_date: str,
    *,
    db: Optional[Session] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Return the single scheduled row for a date, creating it atomically."""
    session, owned = _session_scope(db)
    try:
        row = session.scalar(
            select(Topic).where(
                Topic.source == "scheduled",
                Topic.scheduled_date == scheduled_date,
            )
        )
        if row is not None:
            return topic_to_dict(row), False
        row = Topic(
            source="scheduled",
            scheduled_date=scheduled_date,
            chat_id=int(chat_id),
            status="pending",
        )
        session.add(row)
        try:
            session.commit()
            session.refresh(row)
            return topic_to_dict(row), True
        except IntegrityError:
            session.rollback()
            existing = session.scalar(
                select(Topic).where(
                    Topic.source == "scheduled",
                    Topic.scheduled_date == scheduled_date,
                )
            )
            if existing is None:
                raise
            return topic_to_dict(existing), False
    finally:
        if owned:
            session.close()


def get_topic(topic_id: int, *, db: Optional[Session] = None) -> Optional[Dict[str, Any]]:
    session, owned = _session_scope(db)
    try:
        row = session.get(Topic, int(topic_id))
        if row is None:
            return None
        avg, count = _topic_ratings_map(session, [row.id]).get(
            row.id, (float(DEFAULT_TOPIC_RATING), 0)
        )
        return topic_to_dict(row, rating=avg, rating_count=count)
    finally:
        if owned:
            session.close()


def get_topic_by_id(topic_id: int, *, db: Optional[Session] = None) -> Optional[Dict[str, Any]]:
    return get_topic(topic_id, db=db)


def get_topic_by_message(
    chat_id: int,
    message_id: int,
    *,
    db: Optional[Session] = None,
) -> Optional[Dict[str, Any]]:
    """Find the bot-published topic behind a Telegram message id in a chat."""
    session, owned = _session_scope(db)
    try:
        row = session.scalar(
            select(Topic)
            .where(
                Topic.telegram_message_id == int(message_id),
                Topic.chat_id.in_(chat_id_variants(int(chat_id))),
            )
            .order_by(Topic.id.desc())
            .limit(1)
        )
        if row is None:
            return None
        avg, count = _topic_ratings_map(session, [row.id]).get(
            row.id, (float(DEFAULT_TOPIC_RATING), 0)
        )
        return topic_to_dict(row, rating=avg, rating_count=count)
    finally:
        if owned:
            session.close()


def get_topic_rating(
    topic_id: int,
    *,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    session, owned = _session_scope(db)
    try:
        avg, count = _topic_ratings_map(session, [int(topic_id)]).get(
            int(topic_id), (float(DEFAULT_TOPIC_RATING), 0)
        )
        return {
            "topic_id": int(topic_id),
            "rating": avg,
            "rating_count": count,
            "is_default": count == 0,
        }
    finally:
        if owned:
            session.close()


def set_topic_rating(
    topic_id: int,
    user_id: int,
    value: Any,
    *,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Create or update one user's rounded 1..5 rating for a topic."""
    normalized = normalize_topic_rating(value)
    session, owned = _session_scope(db)
    try:
        row = session.get(Topic, int(topic_id))
        if row is None:
            raise TopicError(f"Topic {topic_id} not found")
        rating = session.scalar(
            select(TopicRating).where(
                TopicRating.topic_id == int(topic_id),
                TopicRating.user_id == int(user_id),
            )
        )
        was_update = rating is not None
        if rating is None:
            rating = TopicRating(
                topic_id=int(topic_id),
                user_id=int(user_id),
                value=normalized,
            )
            session.add(rating)
        else:
            rating.value = normalized
            rating.updated_at = _utcnow()
        session.commit()
        avg, count = _topic_ratings_map(session, [int(topic_id)]).get(
            int(topic_id), (float(DEFAULT_TOPIC_RATING), 0)
        )
        return {
            "topic_id": int(topic_id),
            "user_id": int(user_id),
            "value": normalized,
            "rating": avg,
            "rating_count": count,
            "updated": was_update,
        }
    except Exception:
        session.rollback()
        raise
    finally:
        if owned:
            session.close()


def update_topic(
    topic_id: int,
    *,
    db: Optional[Session] = None,
    **fields: Any,
) -> Optional[Dict[str, Any]]:
    allowed = {
        "title", "content", "category", "source", "requested_by_user_id",
        "requested_subject", "request_instructions", "change_requested",
        "chat_id", "telegram_message_id", "published_at", "pinned_at",
        "status", "scheduled_date", "generation_attempts", "publish_attempts",
        "pin_attempts", "generation_error", "publish_error", "pin_error",
        "edit_version",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise TopicError(f"Unsupported topic fields: {', '.join(sorted(unknown))}")
    if "published_at" in fields:
        fields["published_at"] = _to_utc_naive(fields["published_at"])
    if "pinned_at" in fields:
        fields["pinned_at"] = _to_utc_naive(fields["pinned_at"])
    session, owned = _session_scope(db)
    try:
        row = session.get(Topic, int(topic_id))
        if row is None:
            return None
        for key, value in fields.items():
            setattr(row, key, value)
        row.updated_at = _utcnow()
        session.commit()
        session.refresh(row)
        return topic_to_dict(row)
    except Exception:
        session.rollback()
        raise
    finally:
        if owned:
            session.close()


def claim_topic_status(
    topic_id: int,
    from_statuses: Iterable[str],
    to_status: str,
    *,
    increment_field: Optional[str] = None,
    db: Optional[Session] = None,
) -> bool:
    """Atomically move one row between states so concurrent workers cannot both claim it."""
    statuses = [str(s) for s in from_statuses]
    values: Dict[str, Any] = {"status": to_status, "updated_at": _utcnow()}
    if increment_field in {
        "generation_attempts", "publish_attempts", "pin_attempts"
    }:
        column = getattr(Topic, increment_field)
        values[increment_field] = column + 1
    session, owned = _session_scope(db)
    try:
        result = session.execute(
            update(Topic)
            .where(Topic.id == int(topic_id), Topic.status.in_(statuses))
            .values(**values)
        )
        session.commit()
        return int(result.rowcount or 0) == 1
    except Exception:
        session.rollback()
        raise
    finally:
        if owned:
            session.close()


def list_topics_by_status(
    statuses: Iterable[str],
    *,
    limit: int = 100,
    db: Optional[Session] = None,
) -> List[Dict[str, Any]]:
    status_list = [str(s) for s in statuses]
    session, owned = _session_scope(db)
    try:
        rows = list(
            session.scalars(
                select(Topic)
                .where(Topic.status.in_(status_list))
                .order_by(Topic.created_at.asc(), Topic.id.asc())
                .limit(max(1, min(int(limit or 100), 500)))
            ).all()
        )
        return [topic_to_dict(row) for row in rows]
    finally:
        if owned:
            session.close()


def get_current_topic(
    chat_id: Optional[int] = None,
    *,
    db: Optional[Session] = None,
) -> Optional[Dict[str, Any]]:
    """Return the currently published/pinned topic for change-topic context."""
    session, owned = _session_scope(db)
    try:
        stmt = select(Topic).where(
            Topic.telegram_message_id.is_not(None),
            Topic.status.in_(["published", "pinning", "pinned", "pin_failed"]),
        )
        if chat_id is not None:
            from models import chat_id_variants

            stmt = stmt.where(Topic.chat_id.in_(chat_id_variants(int(chat_id))))
        row = session.scalar(
            stmt.order_by(
                Topic.published_at.desc(),
                Topic.created_at.desc(),
                Topic.id.desc(),
            ).limit(1)
        )
        return topic_to_dict(row) if row is not None else None
    finally:
        if owned:
            session.close()


__all__ = [
    "DEFAULT_TOPIC_RATING",
    "MAX_GENERATION_ATTEMPTS",
    "SIMILARITY_THRESHOLD",
    "TopicError",
    "TopicGenerationError",
    "TopicOutputRejected",
    "TopicValidationError",
    "claim_topic_status",
    "create_topic_record",
    "find_similar_topic",
    "format_topic_history",
    "generate_topics",
    "get_current_topic",
    "get_or_create_scheduled_topic",
    "get_topic",
    "get_topic_by_id",
    "get_topic_by_message",
    "get_topic_history",
    "get_topic_rating",
    "is_similar_to_history",
    "list_topics_by_status",
    "load_topic_prompt_template",
    "normalize_topic_rating",
    "parse_topic_json",
    "parse_topic_rating_number",
    "render_topic_prompt",
    "set_topic_rating",
    "topic_similarity",
    "topic_to_dict",
    "update_topic",
    "validate_generated_topics",
]
