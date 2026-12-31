from __future__ import annotations

import json
import re
from typing import Any

from .llm_client import BaseLLMClient, ChatMessage, LLMError
from .reading_card import TEMPLATE_VERSION, _SECTION_TITLES, generate_reading_card

LLM_TEMPLATE_VERSION = "reading-card-v1-llm-draft"
EXPECTED_KEYS = ["problem", "method", "experiments", "contributions", "limitations", "questions", "follow_up"]


def _clean_text(value: Any, max_chars: int = 6000) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:max_chars]


def _chunk_payload(chunks: list[dict[str, Any]], max_chunks: int = 10, max_chars_each: int = 900) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ch in chunks[:max_chunks]:
        text = _clean_text(ch.get("text"), max_chars_each)
        if not text:
            continue
        out.append(
            {
                "chunk_id": ch.get("id"),
                "page_start": ch.get("page_start"),
                "page_end": ch.get("page_end"),
                "section_path": ch.get("section_path"),
                "text": text,
            }
        )
    return out


def _section_from_list(sections: Any, key: str) -> dict[str, Any] | None:
    if isinstance(sections, dict):
        value = sections.get(key)
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            return {"key": key, "content": value}
        return None
    if isinstance(sections, list):
        for sec in sections:
            if isinstance(sec, dict) and str(sec.get("key") or "") == key:
                return sec
    return None


def normalize_llm_reading_card(
    obj: dict[str, Any],
    *,
    fallback_card: dict[str, Any],
    profile_name: str,
    existing_notes: str | None = None,
) -> dict[str, Any]:
    """Normalize an LLM JSON object into the stable reading-card schema.

    The function is intentionally conservative. Missing or malformed sections are filled
    from the deterministic template so a bad draft does not break the Web UI or Agent API.
    """
    fallback_sections = {s.get("key"): s for s in fallback_card.get("sections") or [] if isinstance(s, dict)}
    sections_obj = obj.get("sections")
    normalized_sections: list[dict[str, Any]] = []
    for key in EXPECTED_KEYS:
        candidate = _section_from_list(sections_obj, key) or {}
        fallback = fallback_sections.get(key, {})
        content = candidate.get("content") if isinstance(candidate, dict) else None
        if isinstance(content, list):
            content = "\n".join(f"- {x}" for x in content if str(x).strip())
        content = str(content or fallback.get("content") or "").strip()
        title = str(candidate.get("title") or fallback.get("title") or _SECTION_TITLES.get(key, key))
        evidence = candidate.get("evidence") if isinstance(candidate.get("evidence"), list) else []
        normalized_sections.append({"key": key, "title": title, "content": content, "evidence": evidence})

    evidence = obj.get("evidence") if isinstance(obj.get("evidence"), list) else fallback_card.get("evidence") or []
    notes_parts: list[str] = []
    if existing_notes:
        notes_parts.append(str(existing_notes))
    if obj.get("notes"):
        notes_parts.append(str(obj.get("notes")))
    return {
        "profile_name": profile_name,
        "status": str(obj.get("status") or "draft"),
        "source": "llm",
        "template_version": LLM_TEMPLATE_VERSION,
        "summary": str(obj.get("summary") or fallback_card.get("summary") or "").strip(),
        "sections": normalized_sections,
        "evidence": evidence,
        "notes": "\n\n".join(notes_parts).strip(),
        "llm_raw": obj,
    }


def build_reading_card_messages(
    paper: dict[str, Any],
    *,
    chunks: list[dict[str, Any]] | None = None,
    score: dict[str, Any] | None = None,
    triage: dict[str, Any] | None = None,
    profile_name: str = "default",
    profile: dict[str, Any] | None = None,
    max_context_chars: int = 9000,
) -> list[ChatMessage]:
    chunk_payload = _chunk_payload(chunks or [], max_chunks=12)
    payload = {
        "profile_name": profile_name,
        "profile": {
            "description": (profile or {}).get("description"),
            "project_context": (profile or {}).get("project_context"),
            "positive_keywords": list(((profile or {}).get("positive_keywords") or {}).keys())[:80],
        },
        "paper": {
            "id": paper.get("id"),
            "source": paper.get("source"),
            "source_id": paper.get("source_id"),
            "title": paper.get("title"),
            "abstract": _clean_text(paper.get("abstract"), max_context_chars),
            "authors": paper.get("authors"),
            "primary_category": paper.get("primary_category"),
            "published_at": paper.get("published_at"),
        },
        "score": score or {},
        "triage": triage or {},
        "evidence_chunks": chunk_payload,
    }
    user_json = json.dumps(payload, ensure_ascii=False)
    if len(user_json) > max_context_chars:
        payload["paper"]["abstract"] = _clean_text(paper.get("abstract"), max_context_chars // 3)
        payload["evidence_chunks"] = chunk_payload[:6]
        user_json = json.dumps(payload, ensure_ascii=False)[:max_context_chars]

    system = """
You are a careful research assistant drafting an editable scientific paper reading card.
Return STRICT JSON only. Do not include Markdown fences.
Use the evidence chunks when helpful, but do not invent facts. Write concise Chinese unless the paper content requires English terms.
The JSON schema is:
{
  "summary": "1-3 sentence summary",
  "sections": [
    {"key":"problem", "title":"问题 / 研究动机", "content":"...", "evidence":[{"chunk_id":1}]},
    {"key":"method", "title":"方法 / 技术路线", "content":"...", "evidence":[]},
    {"key":"experiments", "title":"实验 / 数据集 / 指标", "content":"...", "evidence":[]},
    {"key":"contributions", "title":"主要贡献", "content":"...", "evidence":[]},
    {"key":"limitations", "title":"局限 / 风险", "content":"...", "evidence":[]},
    {"key":"questions", "title":"待读问题", "content":"...", "evidence":[]},
    {"key":"follow_up", "title":"下一步动作", "content":"...", "evidence":[]}
  ],
  "evidence": [],
  "notes": "optional drafting notes"
}
""".strip()
    return [ChatMessage("system", system), ChatMessage("user", user_json)]


def draft_reading_card_with_llm(
    paper: dict[str, Any],
    *,
    chunks: list[dict[str, Any]] | None = None,
    score: dict[str, Any] | None = None,
    triage: dict[str, Any] | None = None,
    profile_name: str = "default",
    profile: dict[str, Any] | None = None,
    existing_notes: str | None = None,
    client: BaseLLMClient,
    max_context_chars: int = 9000,
) -> dict[str, Any]:
    fallback = generate_reading_card(
        paper,
        chunks=chunks,
        score=score,
        triage=triage,
        profile_name=profile_name,
        existing_notes=existing_notes,
    )
    messages = build_reading_card_messages(
        paper,
        chunks=chunks,
        score=score,
        triage=triage,
        profile_name=profile_name,
        profile=profile,
        max_context_chars=max_context_chars,
    )
    try:
        obj = client.chat_json(messages, schema_hint="reading_card_v1")
    except Exception as exc:
        raise LLMError(f"reading-card LLM draft failed: {exc}") from exc
    card = normalize_llm_reading_card(obj, fallback_card=fallback, profile_name=profile_name, existing_notes=existing_notes)
    if not card.get("summary") and not card.get("sections"):
        raise LLMError("reading-card LLM draft returned an empty card")
    return card
