from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from .models import ConferencePaperRecord


def load_conference_jsonl(path: str | Path, *, default_venue: str | None = None, default_year: int | None = None, limit: int | None = None) -> Iterable[ConferencePaperRecord]:
    p = Path(path)
    count = 0
    for line_no, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        data = json.loads(line)
        venue = str(data.get("venue") or default_venue or "CONF")
        year = int(data.get("year") or default_year or 0)
        paper_id = str(data.get("paper_id") or data.get("id") or data.get("source_id") or f"line-{line_no}")
        authors = data.get("authors") or []
        if isinstance(authors, str):
            authors = [a.strip() for a in authors.split(",") if a.strip()]
        rec = ConferencePaperRecord(
            venue=venue,
            year=year,
            paper_id=paper_id,
            title=str(data.get("title") or f"Untitled {venue} {paper_id}"),
            authors=[str(a) for a in authors],
            abstract=data.get("abstract"),
            html_url=data.get("html_url") or data.get("url"),
            pdf_url=data.get("pdf_url"),
            doi=data.get("doi"),
            arxiv_id=data.get("arxiv_id"),
            keywords=[str(x) for x in (data.get("keywords") or [])],
            publication_type=data.get("publication_type"),
            booktitle=data.get("booktitle"),
            source=str(data.get("source") or "jsonl"),
            raw={"jsonl": data},
        )
        yield rec
        count += 1
        if limit is not None and count >= limit:
            break
