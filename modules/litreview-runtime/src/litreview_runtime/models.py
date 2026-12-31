from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Paper:
    source: str
    source_id: str
    version: str
    title: str
    abstract: str
    authors: list[str]
    primary_category: str | None
    categories: list[str]
    published_at: str | None
    updated_at: str | None
    pdf_url: str | None
    html_url: str | None
    comment: str | None = None
    journal_ref: str | None = None
    doi: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ScoreResult:
    score: float
    priority: str
    tags: list[str]
    reason: str
    matched_positive: list[str]
    matched_negative: list[str]


@dataclass(slots=True)
class LLMTriageResult:
    relevance_score: float
    novelty_score: float
    practical_value_score: float
    priority: str
    tags: list[str]
    one_line_summary: str
    reason: str
    concerns: list[str]
    suggested_action: str
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def composite_score(self) -> float:
        value = 0.55 * self.relevance_score + 0.20 * self.novelty_score + 0.25 * self.practical_value_score
        return max(0.0, min(1.0, round(value, 4)))
