from __future__ import annotations

import math
import re
from collections import Counter

from .base import ParseQuality, ParseResult

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}")
_SECTION_RE = re.compile(r"\b(abstract|introduction|related work|method|approach|experiments?|evaluation|results?|discussion|conclusion|limitations?)\b", re.I)
_REF_RE = re.compile(r"\b(references|bibliography)\b", re.I)


def _replacement_ratio(text: str) -> float:
    if not text:
        return 1.0
    return text.count("\ufffd") / max(1, len(text))


def _printable_ratio(text: str) -> float:
    if not text:
        return 0.0
    good = 0
    for ch in text:
        if ch.isprintable() or ch in "\r\n\t":
            good += 1
    return good / max(1, len(text))


def _repeated_line_ratio(text: str) -> float:
    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) >= 8]
    if len(lines) < 8:
        return 0.0
    counts = Counter(lines)
    repeated = sum(c - 1 for c in counts.values() if c > 1)
    return repeated / max(1, len(lines))


def _avg_chars_per_page(result: ParseResult, text_len: int) -> float:
    if not result.pages:
        return float(text_len)
    return text_len / max(1, len(result.pages))


def assess_parse_quality(result: ParseResult) -> ParseQuality:
    """Small, dependency-free parse quality heuristic.

    The score is intentionally conservative. It is not a paper-quality score; it only
    answers whether the extracted text is probably useful enough to build chunks and
    evidence search.
    """

    text = (result.plain_text or result.markdown or "").strip()
    lower = text.lower()
    reasons: list[str] = []
    metrics = {
        "text_chars": len(text),
        "page_count": len(result.pages),
        "avg_chars_per_page": round(_avg_chars_per_page(result, len(text)), 2),
        "replacement_ratio": round(_replacement_ratio(text), 6),
        "printable_ratio": round(_printable_ratio(text), 6),
        "repeated_line_ratio": round(_repeated_line_ratio(text), 6),
        "word_count": len(_WORD_RE.findall(text)),
    }

    score = 0.0

    # Text volume. Scientific papers normally have enough text; short notes can still pass softly.
    if len(text) >= 12000:
        score += 0.25
    elif len(text) >= 3000:
        score += 0.21
    elif len(text) >= 800:
        score += 0.14
    elif len(text) >= 250:
        score += 0.07
        reasons.append("low text volume")
    else:
        reasons.append("too little text")

    # Page model / spatial extraction.
    if result.pages:
        score += 0.12
        if metrics["avg_chars_per_page"] < 250 and len(result.pages) >= 2:
            reasons.append("low average text per page")
        else:
            score += 0.05
    else:
        reasons.append("no page-level result")

    # Paper-like structure.
    if "abstract" in lower:
        score += 0.16
    else:
        reasons.append("abstract not detected")
    if _REF_RE.search(text):
        score += 0.14
    else:
        reasons.append("references not detected")
    section_hits = set(m.group(1).lower() for m in _SECTION_RE.finditer(text))
    metrics["section_hit_count"] = len(section_hits)
    if len(section_hits) >= 3:
        score += 0.12
    elif section_hits:
        score += 0.06
    else:
        reasons.append("paper sections not detected")

    # Character health.
    if metrics["replacement_ratio"] <= 0.0005:
        score += 0.06
    else:
        reasons.append("replacement characters detected")
    if metrics["printable_ratio"] >= 0.98:
        score += 0.05
    else:
        reasons.append("non-printable characters detected")
    if metrics["repeated_line_ratio"] <= 0.18:
        score += 0.04
    else:
        reasons.append("many repeated lines")

    # Word density.
    if metrics["word_count"] >= 300:
        score += 0.05
    elif len(text) >= 800:
        reasons.append("low word count")

    # Screenshots/artifacts are useful for agent evidence even if text is imperfect.
    if any(a.get("type") == "page_screenshot" for a in result.artifacts):
        score += 0.02

    if math.isnan(score):
        score = 0.0
    score = max(0.0, min(1.0, round(score, 4)))
    ok = score >= 0.55 and len(text) >= 250
    return ParseQuality(score=score, ok=ok, reasons=reasons, metrics=metrics)
