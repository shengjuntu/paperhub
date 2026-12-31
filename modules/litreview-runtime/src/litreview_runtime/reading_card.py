from __future__ import annotations

import re
from typing import Any

TEMPLATE_VERSION = "reading-card-v1"

_SECTION_TITLES = {
    "problem": "问题 / 研究动机",
    "method": "方法 / 技术路线",
    "experiments": "实验 / 数据集 / 指标",
    "contributions": "主要贡献",
    "limitations": "局限 / 风险",
    "questions": "待读问题",
    "follow_up": "下一步动作",
}


def _sentences(text: str, limit: int = 8) -> list[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    parts = re.split(r"(?<=[.!?。！？])\s+", text)
    out = [p.strip() for p in parts if len(p.strip()) > 12]
    return out[:limit]


def _pick(sentences: list[str], keywords: list[str], fallback: str = "") -> str:
    lowered = [(s, s.lower()) for s in sentences]
    for kw in keywords:
        for original, low in lowered:
            if kw.lower() in low:
                return original
    return fallback or (sentences[0] if sentences else "")


def _join_points(points: list[str], max_items: int = 3) -> str:
    seen: list[str] = []
    for p in points:
        p = re.sub(r"\s+", " ", str(p or "")).strip()
        if not p or p in seen:
            continue
        seen.append(p)
        if len(seen) >= max_items:
            break
    if not seen:
        return ""
    return "\n".join(f"- {x}" for x in seen)


def _evidence_from_chunks(chunks: list[dict[str, Any]], max_items: int = 6) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for ch in chunks[:max_items]:
        text = re.sub(r"\s+", " ", str(ch.get("text") or "")).strip()
        if not text:
            continue
        evidence.append(
            {
                "chunk_id": ch.get("id"),
                "file_id": ch.get("file_id"),
                "parse_run_id": ch.get("parse_run_id"),
                "page_start": ch.get("page_start"),
                "page_end": ch.get("page_end"),
                "section_path": ch.get("section_path"),
                "snippet": text[:480],
            }
        )
    return evidence


def generate_reading_card(
    paper: dict[str, Any],
    *,
    chunks: list[dict[str, Any]] | None = None,
    score: dict[str, Any] | None = None,
    triage: dict[str, Any] | None = None,
    profile_name: str = "default",
    existing_notes: str | None = None,
) -> dict[str, Any]:
    """Generate a deterministic, editable reading card.

    This intentionally does not call an LLM. It creates a stable scaffold from title,
    abstract, score/triage, and local evidence chunks. Later LLM readers can reuse the
    same schema and overwrite only selected sections.
    """
    title = str(paper.get("title") or "Untitled")
    abstract = str(paper.get("abstract") or "")
    source = str(paper.get("source") or "")
    source_id = str(paper.get("source_id") or "")
    sentences = _sentences(abstract, limit=10)
    chunks = chunks or []
    chunk_texts = [str(c.get("text") or "") for c in chunks[:12]]
    chunk_sentences = _sentences(" ".join(chunk_texts), limit=12)

    method = _pick(
        sentences + chunk_sentences,
        ["we propose", "we present", "we introduce", "we develop", "method", "framework", "approach", "pipeline"],
        "待补充：阅读 Method/Approach 部分后填写。",
    )
    experiments = _pick(
        sentences + chunk_sentences,
        ["experiment", "evaluate", "benchmark", "dataset", "results", "ablation", "metric"],
        "待补充：阅读 Experiments/Evaluation 部分后填写。",
    )
    problem = _pick(
        sentences,
        ["problem", "challenge", "limitations", "study", "investigate", "aim"],
        sentences[0] if sentences else "待补充：先阅读摘要和引言，明确论文试图解决的问题。",
    )

    score_reason = (score or {}).get("reason") or ""
    triage_summary = (triage or {}).get("one_line_summary") or (triage or {}).get("reason") or ""
    tags = (score or {}).get("tags") or (triage or {}).get("tags") or []
    suggested_action = (triage or {}).get("suggested_action") or "read_later"

    contribution_points = [triage_summary, score_reason]
    if tags:
        contribution_points.append("相关标签：" + ", ".join(map(str, tags)))
    if not any(contribution_points):
        contribution_points.append(f"围绕《{title}》建立贡献点摘要，精读后补充创新性和和已有工作的差异。")

    limitations = _join_points(
        [
            "待检查：实验是否覆盖真实场景、长尾案例和消融对比。",
            "待检查：方法是否依赖特定数据、工具调用、提示词或私有模型能力。",
            "待检查：和核心论文/参考文献树中的基线相比，是否只是小幅工程改进。",
        ],
        max_items=3,
    )
    questions = _join_points(
        [
            "这篇论文和当前核心论文池中哪条路线最接近？",
            "是否值得加入 deep_read 或 core_candidate？",
            "有没有需要继续追踪的代码、数据集或后续引用？",
        ],
        max_items=3,
    )
    action_map = {
        "deep_read": "建议精读：补全方法细节、实验设置、局限和可复现性判断。",
        "read_later": "建议待读：先保留在阅读队列，等相关论文聚合后再比较。",
        "skim": "建议快速浏览：重点看摘要、图表、实验结论和相关工作。",
        "ignore": "建议暂时忽略：保留记录，但不进入近期阅读队列。",
    }

    sections = [
        {"key": "problem", "title": _SECTION_TITLES["problem"], "content": problem, "evidence": []},
        {"key": "method", "title": _SECTION_TITLES["method"], "content": method, "evidence": []},
        {"key": "experiments", "title": _SECTION_TITLES["experiments"], "content": experiments, "evidence": []},
        {"key": "contributions", "title": _SECTION_TITLES["contributions"], "content": _join_points(contribution_points, max_items=4), "evidence": []},
        {"key": "limitations", "title": _SECTION_TITLES["limitations"], "content": limitations, "evidence": []},
        {"key": "questions", "title": _SECTION_TITLES["questions"], "content": questions, "evidence": []},
        {"key": "follow_up", "title": _SECTION_TITLES["follow_up"], "content": action_map.get(suggested_action, action_map["read_later"]), "evidence": []},
    ]

    evidence = _evidence_from_chunks(chunks)
    summary_bits = [title]
    if source or source_id:
        summary_bits.append(f"{source}:{source_id}".strip(":"))
    if triage_summary:
        summary_bits.append(triage_summary)
    elif sentences:
        summary_bits.append(sentences[0])

    return {
        "profile_name": profile_name,
        "status": "draft",
        "source": "template",
        "template_version": TEMPLATE_VERSION,
        "summary": " · ".join(summary_bits[:3]),
        "sections": sections,
        "evidence": evidence,
        "notes": existing_notes or "",
    }


def card_to_markdown(card: dict[str, Any], paper: dict[str, Any] | None = None) -> str:
    paper = paper or {}
    title = paper.get("title") or card.get("summary") or "Reading Card"
    lines = [f"# {title}", ""]
    if paper.get("source") or paper.get("source_id"):
        lines.append(f"- Source: {paper.get('source') or ''}:{paper.get('source_id') or ''}")
    if paper.get("published_at"):
        lines.append(f"- Published: {paper.get('published_at')}")
    if card.get("status"):
        lines.append(f"- Status: {card.get('status')}")
    if card.get("summary"):
        lines.extend(["", "## 摘要", str(card.get("summary"))])
    for sec in card.get("sections") or []:
        lines.extend(["", f"## {sec.get('title') or sec.get('key')}", str(sec.get("content") or "")])
    if card.get("notes"):
        lines.extend(["", "## 手工笔记", str(card.get("notes"))])
    evidence = card.get("evidence") or []
    if evidence:
        lines.extend(["", "## 证据片段"])
        for ev in evidence:
            loc = []
            if ev.get("chunk_id") is not None:
                loc.append(f"chunk #{ev.get('chunk_id')}")
            if ev.get("page_start") is not None:
                loc.append(f"pages {ev.get('page_start')}-{ev.get('page_end') or ev.get('page_start')}")
            lines.append(f"- {' · '.join(loc) or 'evidence'}: {ev.get('snippet') or ''}")
    return "\n".join(lines).rstrip() + "\n"
