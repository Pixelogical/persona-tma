"""Persian/Arabic-aware text normalization for chat-history search."""
from __future__ import annotations

import re
import unicodedata
from typing import List

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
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
    }
)
_MARKS_RE = re.compile(r"[\u0640\u064b-\u065f\u0670\u06d6-\u06ed]")
_ZERO_WIDTH = {"\u200c", "\u200d", "\u200b", "\ufeff"}


def normalize_text(value: object) -> str:
    """Fold case, Arabic/Persian letter variants, digits, diacritics and ZWNJ.

    The original text is always preserved separately in the database; this
    normalized form is only used for matching and FTS indexing.
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = _MARKS_RE.sub("", text)
    text = text.casefold().translate(_DIGITS).translate(_ARABIC_FOLD)
    out: List[str] = []
    for ch in text:
        if ch in _ZERO_WIDTH:
            continue
        if ch.isspace():
            out.append(" ")
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append(" ")
    return " ".join("".join(out).split())


def tokens(value: object, limit: int = 12) -> List[str]:
    return normalize_text(value).split()[:limit]


def fts_query(value: object, *, prefix: bool = True) -> str:
    """Build a safe FTS5 MATCH expression from normalized query tokens."""
    toks = tokens(value)
    parts = []
    for tok in toks:
        safe = tok.replace('"', '""')
        parts.append(f'"{safe}"' + ("*" if prefix else ""))
    return " AND ".join(parts)
