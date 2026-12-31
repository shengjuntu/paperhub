from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ...db import LitReviewDB
from ...models import Paper


@dataclass(slots=True)
class ConferencePaperRecord:
    venue: str
    year: int
    title: str
    authors: list[str] = field(default_factory=list)
    abstract: str = ""
    pdf_url: str | None = None
    html_url: str | None = None
    doi: str | None = None
    source_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def ingest_conference_records(db: LitReviewDB, records: list[ConferencePaperRecord]) -> dict[str, int]:
    inserted = 0
    updated = 0
    for rec in records:
        sid = rec.source_id or f"{rec.venue.lower()}:{rec.year}:{rec.title.lower()[:80]}"
        paper = Paper(
            source="conference",
            source_id=sid,
            version="",
            title=rec.title,
            abstract=rec.abstract,
            authors=rec.authors,
            primary_category=rec.venue,
            categories=[rec.venue, str(rec.year)],
            published_at=f"{rec.year}-01-01T00:00:00+00:00",
            updated_at=None,
            pdf_url=rec.pdf_url,
            html_url=rec.html_url,
            doi=rec.doi,
            raw={"venue": rec.venue, "year": rec.year, **rec.raw},
        )
        _, is_inserted = db.upsert_paper(paper)
        inserted += int(is_inserted)
        updated += int(not is_inserted)
    return {"inserted": inserted, "updated": updated}
