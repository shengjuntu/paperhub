from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from ...models import Paper


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(slots=True)
class ConferencePaperRecord:
    """Small, source-agnostic conference paper record.

    This intentionally mirrors only the stable subset needed by litreview-runtime.
    Heavier crawler-specific fields stay inside raw/extra so adapters can evolve
    without changing the database schema.
    """

    venue: str
    year: int
    paper_id: str
    title: str
    authors: list[str] = field(default_factory=list)
    abstract: str | None = None
    html_url: str | None = None
    pdf_url: str | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    keywords: list[str] = field(default_factory=list)
    publication_type: str | None = None
    booktitle: str | None = None
    source: str = "conference"
    crawl_ts: str = field(default_factory=utc_now)
    status: str = "new"
    error: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_paper(self) -> Paper:
        venue = self.venue.upper().strip()
        source = f"conf:{venue.lower()}"
        source_id = f"{self.year}:{self.paper_id}"
        categories = [venue, f"{venue}-{self.year}"]
        if self.keywords:
            categories.extend([k for k in self.keywords if k not in categories])
        raw = {
            "venue": venue,
            "year": self.year,
            "paper_id": self.paper_id,
            "keywords": self.keywords,
            "publication_type": self.publication_type,
            "booktitle": self.booktitle,
            "crawl_ts": self.crawl_ts,
            "status": self.status,
            "error": self.error,
            "adapter_source": self.source,
            **(self.raw or {}),
        }
        return Paper(
            source=source,
            source_id=source_id,
            version="",
            title=self.title or f"Untitled {venue} {self.paper_id}",
            abstract=self.abstract or "",
            authors=self.authors,
            primary_category=venue,
            categories=categories,
            published_at=f"{self.year}-01-01T00:00:00+00:00" if self.year else None,
            updated_at=self.crawl_ts,
            pdf_url=self.pdf_url,
            html_url=self.html_url,
            comment=self.publication_type,
            journal_ref=self.booktitle,
            doi=self.doi,
            raw=raw,
        )
