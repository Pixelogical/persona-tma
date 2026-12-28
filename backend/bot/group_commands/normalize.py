"""Persian-aware text folding for read-only song/playlist lookup.

The TMA search is left untouched. This module is only used by group commands
so that queries typed with Arabic yeh/kaf, ZWNJ, diacritics or Persian digits
still match names stored in the chart.
"""
from __future__ import annotations

import re
import unicodedata
from typing import List

_DIGITS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)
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
# Harakat / tatweel / Quranic marks that are not meaningful for search.
_MARKS_RE = re.compile(r"[\u0640\u064b-\u065f\u0670\u06d6-\u06ed]")
_ZERO_WIDTH = {"\u200c", "\u200d", "\u200b", "\ufeff"}  # ZWNJ, ZWJ, ZWSP, BOM


def fold_text(value: str) -> str:
    """Normalize case, Arabic/Persian letter variants, digits, punctuation."""
    text = unicodedata.normalize("NFKC", value or "")
    text = _MARKS_RE.sub("", text)
    text = text.casefold().translate(_DIGITS).translate(_ARABIC_FOLD)
    out: List[str] = []
    for ch in text:
        if ch in _ZERO_WIDTH:
            # Drop ZWNJ/ZWJ so "می‌رود" and "میرود" fold to the same word.
            continue
        if ch.isspace():
            out.append(" ")
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append(" ")
    return " ".join("".join(out).split())


def compact_folded(value: str) -> str:
    """Folded text with all spaces removed (matches "می رود" with "میرود")."""
    return fold_text(value).replace(" ", "")


def tokenize_folded(value: str, limit: int = 6) -> List[str]:
    tokens = fold_text(value).split()
    return tokens[:limit]