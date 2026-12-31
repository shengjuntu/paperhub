from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from .models import ScoreResult


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _contains_phrase(text: str, phrase: str) -> bool:
    phrase_norm = _normalize_text(phrase)
    if not phrase_norm:
        return False
    # For simple alpha phrases, avoid partial word hits where possible.
    if re.match(r"^[a-z0-9][a-z0-9\- ]+[a-z0-9]$", phrase_norm):
        return re.search(rf"(?<![a-z0-9]){re.escape(phrase_norm)}(?![a-z0-9])", text) is not None
    return phrase_norm in text


def _freshness_boost(published_at: str | None) -> float:
    if not published_at:
        return 0.0
    try:
        dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
    # A small smooth boost for papers from the last week.
    return 0.08 * math.exp(-days / 7.0)


def score_paper(paper: dict[str, Any], profile: dict[str, Any]) -> ScoreResult:
    title = str(paper.get("title") or "")
    abstract = str(paper.get("abstract") or "")
    primary_category = str(paper.get("primary_category") or "")
    categories = paper.get("categories") or paper.get("categories_json") or []
    if isinstance(categories, str):
        try:
            categories = json.loads(categories)
        except json.JSONDecodeError:
            categories = []

    title_text = _normalize_text(title)
    body_text = _normalize_text(f"{title}\n{abstract}")
    score = 0.18
    matched_positive: list[str] = []
    matched_negative: list[str] = []
    reasons: list[str] = []

    preferred_categories: dict[str, float] = profile.get("preferred_categories", {}) or {}
    for cat in categories:
        if cat in preferred_categories:
            score += float(preferred_categories[cat])
            reasons.append(f"category:{cat}")
            break
    if primary_category in preferred_categories:
        score += float(preferred_categories[primary_category]) * 0.5

    positive_keywords: dict[str, float] = profile.get("positive_keywords", {}) or {}
    for kw, weight in positive_keywords.items():
        if _contains_phrase(body_text, kw):
            w = float(weight)
            # Title matches are much more important for triage.
            if _contains_phrase(title_text, kw):
                w *= 1.8
            score += w
            matched_positive.append(kw)

    negative_keywords: dict[str, float] = profile.get("negative_keywords", {}) or {}
    for kw, weight in negative_keywords.items():
        if _contains_phrase(body_text, kw):
            score -= float(weight)
            matched_negative.append(kw)

    score += _freshness_boost(paper.get("published_at"))
    score = max(0.0, min(1.0, score))

    if score >= 0.70:
        priority = "high"
    elif score >= 0.42:
        priority = "medium"
    else:
        priority = "low"

    tag_rules: dict[str, list[str]] = profile.get("tag_rules", {}) or {}
    tags: list[str] = []
    for tag, rules in tag_rules.items():
        if any(_contains_phrase(body_text, rule) for rule in rules):
            tags.append(tag)

    if matched_positive:
        reasons.append("positive=" + ", ".join(matched_positive[:8]))
    if matched_negative:
        reasons.append("negative=" + ", ".join(matched_negative[:5]))
    if not reasons:
        reasons.append("baseline recency/category score")

    return ScoreResult(
        score=round(score, 4),
        priority=priority,
        tags=tags,
        reason="; ".join(reasons),
        matched_positive=matched_positive,
        matched_negative=matched_negative,
    )
