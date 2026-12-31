from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import LitReviewDB


def since_days_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _decode(row: Any, key: str, default: Any) -> Any:
    value = row[key] if key in row.keys() else None
    if value is None:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default


def _fmt_list(items: list[str], limit: int = 8) -> str:
    if not items:
        return "-"
    return ", ".join(items[:limit]) + (" ..." if len(items) > limit else "")


def render_markdown_report(db: LitReviewDB, profile_name: str, days: int = 1, limit: int = 80) -> str:
    since = since_days_iso(days)
    rows = db.list_report_papers(profile_name=profile_name, since=since, limit=limit)
    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    lines: list[str] = []
    lines.append(f"# Daily arXiv Radar ({profile_name})")
    lines.append("")
    lines.append(f"Generated: `{generated_at}`")
    lines.append(f"Window: last {days} day(s)")
    lines.append(f"Papers: {len(rows)}")
    lines.append("")

    if not rows:
        lines.append("No scored papers found. Run `litreview ingest-arxiv` and `litreview score` or `litreview triage` first.")
        lines.append("")
        return "\n".join(lines)

    for priority in ["high", "medium", "low"]:
        group = [r for r in rows if r["priority"] == priority]
        if not group:
            continue
        lines.append(f"## {priority.upper()} priority")
        lines.append("")
        for i, r in enumerate(group, 1):
            tags = _decode(r, "tags_json", [])
            llm_tags = _decode(r, "llm_tags_json", [])
            concerns = _decode(r, "concerns_json", [])
            authors = _decode(r, "authors_json", [])
            marks = [x for x in str(r["marks_csv"] or "").split(",") if x] if "marks_csv" in r.keys() else []
            authors_text = ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else "")
            tag_text = _fmt_list(list(dict.fromkeys(tags + llm_tags)))
            score = float(r["score"])
            lines.append(f"### {i}. {r['title']}")
            lines.append("")
            lines.append(f"- arXiv: `{r['source_id']}` {r['version'] or ''}")
            lines.append(f"- Score: `{score:.3f}` / Priority: `{r['priority']}`")
            if r["llm_composite_score"] is not None:
                lines.append(
                    f"- LLM triage: `{float(r['llm_composite_score']):.3f}` "
                    f"/ action: `{r['suggested_action'] or '-'}` "
                    f"/ model: `{r['llm_provider'] or '-'}:{r['llm_model'] or '-'}`"
                )
            lines.append(f"- Category: `{r['primary_category'] or '-'}`")
            lines.append(f"- Tags: {tag_text}")
            if marks:
                lines.append(f"- Marks: {_fmt_list(marks)}")
            lines.append(f"- Authors: {authors_text or '-'}")
            if r["html_url"]:
                lines.append(f"- HTML/Abs: {r['html_url']}")
            if r["pdf_url"]:
                lines.append(f"- PDF: {r['pdf_url']}")
            if r["one_line_summary"]:
                lines.append(f"- Summary: {r['one_line_summary']}")
            if r["llm_reason"]:
                lines.append(f"- LLM reason: {r['llm_reason']}")
            lines.append(f"- Rule reason: {r['reason'] or '-'}")
            if concerns:
                lines.append(f"- Concerns: {_fmt_list(concerns)}")
            abstract = (r["abstract"] or "").strip()
            if abstract:
                lines.append("")
                lines.append("> " + abstract[:900].replace("\n", " ") + ("..." if len(abstract) > 900 else ""))
            lines.append("")
    return "\n".join(lines)


def write_report(text: str, report_dir: str | Path, filename: str | None = None) -> Path:
    d = Path(report_dir)
    d.mkdir(parents=True, exist_ok=True)
    if filename is None:
        filename = "arxiv-radar-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".md"
    path = d / filename
    path.write_text(text, encoding="utf-8")
    return path
