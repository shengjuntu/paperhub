from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from ...db import LitReviewDB
from .jsonl import load_conference_jsonl
from .models import ConferencePaperRecord
from .openreview import OpenReviewConferenceAdapter

SUPPORTED_VENUES = ["iclr", "neurips"]


def iter_conference_records(
    *,
    venue: str,
    year: int,
    source: str = "auto",
    jsonl_path: str | Path | None = None,
    accepted_only: bool = False,
    limit: int | None = None,
    timeout_sec: float = 30.0,
    user_agent: str | None = None,
) -> Iterable[ConferencePaperRecord]:
    venue_l = venue.lower().strip()
    if source == "jsonl" or jsonl_path:
        if not jsonl_path:
            raise ValueError("jsonl_path is required when source=jsonl")
        yield from load_conference_jsonl(jsonl_path, default_venue=venue.upper(), default_year=year, limit=limit)
        return
    if source not in {"auto", "openreview"}:
        raise ValueError(f"unsupported conference ingest source: {source}")
    if OpenReviewConferenceAdapter.supports(venue_l):
        adapter = OpenReviewConferenceAdapter(venue_l, accepted_only=accepted_only, timeout_sec=timeout_sec, user_agent=user_agent)
        yield from adapter.iter_papers(year, limit=limit)
        return
    raise ValueError(f"unsupported venue for lite ingest: {venue}. Supported: {', '.join(SUPPORTED_VENUES)} or source=jsonl")


def ingest_conference(
    db: LitReviewDB,
    *,
    venue: str,
    year: int,
    source: str = "auto",
    jsonl_path: str | Path | None = None,
    accepted_only: bool = False,
    limit: int | None = None,
    timeout_sec: float = 30.0,
    user_agent: str | None = None,
) -> dict[str, Any]:
    query = f"venue={venue} year={year} source={source} accepted_only={accepted_only} limit={limit or '-'}"
    run_id = db.begin_ingest_run(f"conf:{venue.lower()}", query)
    inserted = 0
    updated = 0
    skipped = 0
    errors: list[str] = []
    try:
        for rec in iter_conference_records(
            venue=venue,
            year=year,
            source=source,
            jsonl_path=jsonl_path,
            accepted_only=accepted_only,
            limit=limit,
            timeout_sec=timeout_sec,
            user_agent=user_agent,
        ):
            if rec.status == "failed":
                skipped += 1
                if rec.error:
                    errors.append(rec.error)
                continue
            paper = rec.to_paper()
            _, is_inserted = db.upsert_paper(paper)
            if is_inserted:
                inserted += 1
            else:
                updated += 1
        db.finish_ingest_run(run_id, "success", inserted, updated, error=("; ".join(errors[:5]) if errors else None))
        return {
            "status": "success",
            "run_id": run_id,
            "venue": venue.upper(),
            "year": year,
            "source": source,
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "errors": errors[:20],
        }
    except Exception as exc:
        db.finish_ingest_run(run_id, "failed", inserted, updated, error=str(exc))
        raise
