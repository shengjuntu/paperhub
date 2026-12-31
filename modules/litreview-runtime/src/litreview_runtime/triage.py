from __future__ import annotations

import json
from typing import Any

from .llm_client import BaseLLMClient, ChatMessage
from .models import LLMTriageResult, ScoreResult
from .scoring import score_paper


def _clamp01(value: Any, default: float = 0.0) -> float:
    try:
        x = float(value)
    except Exception:
        return default
    return max(0.0, min(1.0, x))


def _clean_priority(value: Any, score: float) -> str:
    text = str(value or "").lower().strip()
    if text in {"high", "medium", "low"}:
        return text
    if score >= 0.72:
        return "high"
    if score >= 0.45:
        return "medium"
    return "low"


def _list_of_str(value: Any, limit: int = 8) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",")]
    elif isinstance(value, list):
        parts = [str(x).strip() for x in value]
    else:
        parts = [str(value).strip()]
    return [p for p in parts if p][:limit]


def normalize_llm_triage(obj: dict[str, Any]) -> LLMTriageResult:
    relevance = _clamp01(obj.get("relevance_score"), 0.0)
    novelty = _clamp01(obj.get("novelty_score"), 0.0)
    practical = _clamp01(obj.get("practical_value_score"), 0.0)
    composite = 0.55 * relevance + 0.20 * novelty + 0.25 * practical
    return LLMTriageResult(
        relevance_score=round(relevance, 4),
        novelty_score=round(novelty, 4),
        practical_value_score=round(practical, 4),
        priority=_clean_priority(obj.get("priority"), composite),
        tags=_list_of_str(obj.get("tags"), limit=10),
        one_line_summary=str(obj.get("one_line_summary") or obj.get("summary") or "").strip(),
        reason=str(obj.get("reason") or "").strip(),
        concerns=_list_of_str(obj.get("concerns"), limit=8),
        suggested_action=str(obj.get("suggested_action") or "read_later").strip(),
        raw=obj,
    )


def build_triage_messages(
    paper: dict[str, Any],
    profile_name: str,
    profile: dict[str, Any],
    rule_score: ScoreResult,
    *,
    max_abstract_chars: int = 4500,
) -> list[ChatMessage]:
    profile_brief = {
        "profile_name": profile_name,
        "description": profile.get("description", ""),
        "preferred_categories": profile.get("preferred_categories", {}),
        "positive_keywords": list((profile.get("positive_keywords") or {}).keys())[:80],
        "negative_keywords": list((profile.get("negative_keywords") or {}).keys())[:50],
        "project_context": profile.get("project_context", []),
    }
    paper_brief = {
        "source": paper.get("source"),
        "source_id": paper.get("source_id"),
        "title": paper.get("title"),
        "authors": paper.get("authors") or [],
        "primary_category": paper.get("primary_category"),
        "categories": paper.get("categories") or [],
        "published_at": paper.get("published_at"),
        "comment": paper.get("comment"),
        "abstract": str(paper.get("abstract") or "")[:max_abstract_chars],
        "rule_score": {
            "score": rule_score.score,
            "priority": rule_score.priority,
            "tags": rule_score.tags,
            "reason": rule_score.reason,
            "matched_positive": rule_score.matched_positive,
            "matched_negative": rule_score.matched_negative,
        },
    }
    system = (
        "You are a strict literature triage agent for an AI research engineer. "
        "Decide whether a new paper is worth reading based only on the metadata and abstract. "
        "Be conservative: do not overrate generic papers. Prefer work that may affect agent systems, reasoning, "
        "retrieval/memory, knowledge systems, ASR/audio AI, evaluation, or practical AI infrastructure when the profile says so. "
        "Return JSON only."
    )
    user = {
        "task": "Score this paper for daily arXiv radar triage.",
        "output_schema": {
            "relevance_score": "float 0..1: fit to the profile and current projects",
            "novelty_score": "float 0..1: whether the idea seems non-trivial from abstract/title",
            "practical_value_score": "float 0..1: whether it can inspire implementation, experiments, or architecture",
            "priority": "one of high, medium, low",
            "tags": "short list of topic tags",
            "one_line_summary": "one short sentence",
            "reason": "specific explanation, not generic",
            "concerns": "list of caveats or reasons not to read",
            "suggested_action": "deep_read, read_later, skim, or ignore",
        },
        "profile": profile_brief,
        "paper": paper_brief,
    }
    return [
        ChatMessage(role="system", content=system),
        ChatMessage(role="user", content=json.dumps(user, ensure_ascii=False, indent=2)),
    ]


def merge_rule_and_llm_score(rule_score: ScoreResult, llm_result: LLMTriageResult) -> ScoreResult:
    score = max(0.0, min(1.0, round(0.35 * rule_score.score + 0.65 * llm_result.composite_score, 4)))
    priority = llm_result.priority
    if priority not in {"high", "medium", "low"}:
        priority = "high" if score >= 0.70 else "medium" if score >= 0.42 else "low"
    tags = []
    for t in list(rule_score.tags) + list(llm_result.tags):
        if t and t not in tags:
            tags.append(t)
    reason_parts = []
    if llm_result.one_line_summary:
        reason_parts.append("summary=" + llm_result.one_line_summary)
    if llm_result.reason:
        reason_parts.append("llm=" + llm_result.reason)
    reason_parts.append(f"rule={rule_score.reason}")
    if llm_result.suggested_action:
        reason_parts.append("action=" + llm_result.suggested_action)
    return ScoreResult(
        score=score,
        priority=priority,
        tags=tags[:12],
        reason="; ".join(reason_parts),
        matched_positive=rule_score.matched_positive,
        matched_negative=rule_score.matched_negative,
    )


def triage_paper_with_llm(
    paper: dict[str, Any],
    profile_name: str,
    profile: dict[str, Any],
    client: BaseLLMClient,
    *,
    max_abstract_chars: int = 4500,
) -> tuple[ScoreResult, ScoreResult, LLMTriageResult]:
    rule = score_paper(paper, profile)
    messages = build_triage_messages(
        paper,
        profile_name,
        profile,
        rule,
        max_abstract_chars=max_abstract_chars,
    )
    obj = client.chat_json(messages)
    llm = normalize_llm_triage(obj)
    merged = merge_rule_and_llm_score(rule, llm)
    return rule, merged, llm


def rule_based_triage_result(
    paper: dict[str, Any],
    profile_name: str,
    profile: dict[str, Any],
    rule_score: ScoreResult | None = None,
) -> LLMTriageResult:
    """Create a deterministic local triage result from the transparent rule score.

    This is deliberately not a fake LLM. It gives the Web UI and Agent API a safe
    offline triage path, while keeping the DB schema compatible with later LLM triage.
    """
    rule = rule_score or score_paper(paper, profile)
    score = max(0.0, min(1.0, float(rule.score)))
    title = str(paper.get("title") or "Untitled")
    source = str(paper.get("source") or "")
    source_id = str(paper.get("source_id") or "")
    if score >= 0.78:
        action = "deep_read"
        summary = "High-priority candidate; the rule profile matched strongly."
    elif score >= 0.55:
        action = "read_later"
        summary = "Relevant candidate worth reading after the top papers."
    elif score >= 0.36:
        action = "skim"
        summary = "Moderately related paper; skim before committing time."
    else:
        action = "ignore"
        summary = "Low fit to the current profile based on title and abstract."

    concerns: list[str] = []
    if rule.matched_negative:
        concerns.append("negative keyword match: " + ", ".join(rule.matched_negative[:5]))
    if not rule.matched_positive:
        concerns.append("no positive profile keyword matched")
    if not str(paper.get("abstract") or "").strip():
        concerns.append("missing abstract")

    novelty = 0.45
    body = (str(paper.get("title") or "") + "\n" + str(paper.get("abstract") or "")).lower()
    novelty_hints = ["new", "novel", "first", "benchmark", "dataset", "framework", "system", "agent", "memory", "retrieval"]
    if any(x in body for x in novelty_hints):
        novelty += 0.18
    if score >= 0.75:
        novelty += 0.08
    novelty = max(0.0, min(1.0, novelty))

    practical = max(0.0, min(1.0, 0.28 + 0.72 * score))
    raw = {
        "mode": "local_rule_triage",
        "profile_name": profile_name,
        "paper": {"id": paper.get("id"), "source": source, "source_id": source_id, "title": title},
        "rule_score": {
            "score": rule.score,
            "priority": rule.priority,
            "tags": rule.tags,
            "reason": rule.reason,
            "matched_positive": rule.matched_positive,
            "matched_negative": rule.matched_negative,
        },
    }
    return LLMTriageResult(
        relevance_score=round(score, 4),
        novelty_score=round(novelty, 4),
        practical_value_score=round(practical, 4),
        priority=rule.priority,
        tags=list(rule.tags),
        one_line_summary=summary,
        reason=f"Local deterministic triage from transparent rule score. {rule.reason}",
        concerns=concerns,
        suggested_action=action,
        raw=raw,
    )
