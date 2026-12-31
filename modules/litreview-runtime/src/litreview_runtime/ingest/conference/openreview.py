from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Any, Iterable

from .models import ConferencePaperRecord


def _value(x: Any) -> Any:
    if isinstance(x, dict):
        if "value" in x:
            return x.get("value")
        if "values" in x:
            return x.get("values")
        if "text" in x:
            return x.get("text")
        if "name" in x:
            return x.get("name")
    return x


def _list_value(x: Any) -> list[str]:
    x = _value(x)
    if x is None:
        return []
    if isinstance(x, str):
        # OpenReview sometimes stores authors as one newline/comma separated string.
        if "\n" in x:
            return [p.strip() for p in x.splitlines() if p.strip()]
        return [x.strip()] if x.strip() else []
    if isinstance(x, list):
        return [str(_value(v)).strip() for v in x if str(_value(v) or "").strip()]
    return [str(x).strip()] if str(x).strip() else []


def _str_value(x: Any) -> str | None:
    x = _value(x)
    if x is None:
        return None
    if isinstance(x, list):
        return "; ".join(str(_value(v)) for v in x if _value(v) is not None)
    s = str(x).strip()
    return s or None


class OpenReviewConferenceAdapter:
    """Minimal OpenReview adapter for ICLR/NeurIPS-style conference venues.

    It is deliberately small and stdlib-only so packaged builds do not need the
    OpenReview Python client. The heavier confgrab project can still be used as
    an upstream reference for additional venues/tracks.
    """

    OPENREVIEW_API2 = "https://api2.openreview.net/notes"
    OPENREVIEW_API1 = "https://api.openreview.net/notes"

    VENUE_IDS = {
        "iclr": "ICLR.cc/{year}/Conference",
        "neurips": "NeurIPS.cc/{year}/Conference",
        "nips": "NeurIPS.cc/{year}/Conference",
    }

    def __init__(self, venue: str, *, accepted_only: bool = False, timeout_sec: float = 30.0, user_agent: str | None = None):
        self.venue = venue.lower().strip()
        self.accepted_only = accepted_only
        self.timeout_sec = float(timeout_sec)
        self.user_agent = user_agent or "litreview-runtime/0.3.4 conference-ingest-lite"

    @classmethod
    def supports(cls, venue: str) -> bool:
        return venue.lower().strip() in cls.VENUE_IDS

    def iter_papers(self, year: int, *, limit: int | None = None) -> Iterable[ConferencePaperRecord]:
        if not year:
            raise ValueError("OpenReview conference ingest requires a year")
        venue_id = self.VENUE_IDS[self.venue].format(year=year)
        notes = self._fetch_notes(venue_id)
        count = 0
        for note in notes:
            rec = self.note_to_record(note, venue=self.venue, year=year)
            if self.accepted_only and not self._looks_accepted(note):
                continue
            yield rec
            count += 1
            if limit is not None and count >= limit:
                break

    def _fetch_json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        query = urllib.parse.urlencode(params)
        req = urllib.request.Request(f"{url}?{query}", headers={"User-Agent": self.user_agent})
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:  # nosec - configured public conference endpoint
            return json.loads(resp.read().decode("utf-8"))

    def _fetch_notes(self, venue_id: str) -> list[dict[str, Any]]:
        invitations: list[str] = []
        if self.accepted_only:
            invitations.append(f"{venue_id}/-/Accepted_Submission")
        invitations.extend([f"{venue_id}/-/Submission", f"{venue_id}/-/Blind_Submission"])
        errors: list[str] = []
        for api_url in [self.OPENREVIEW_API2, self.OPENREVIEW_API1]:
            for invitation in invitations:
                try:
                    notes = self._fetch_paginated(api_url, {"invitation": invitation})
                    if notes:
                        return notes
                except Exception as exc:
                    errors.append(f"{api_url} {invitation}: {exc}")
        # API2 content.venueid fallback for venues that do not expose the expected invitations.
        try:
            notes = self._fetch_paginated(self.OPENREVIEW_API2, {"content.venueid": venue_id})
            if notes:
                return notes
        except Exception as exc:
            errors.append(f"api2 content.venueid: {exc}")
        raise RuntimeError("OpenReview ingest failed; " + " | ".join(errors[-4:]))

    def _fetch_paginated(self, api_url: str, base_params: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        page_size = 1000
        while True:
            params = {**base_params, "limit": page_size, "offset": offset}
            data = self._fetch_json(api_url, params)
            notes = data.get("notes") or data.get("results") or []
            if not isinstance(notes, list) or not notes:
                break
            out.extend(notes)
            if len(notes) < page_size:
                break
            offset += len(notes)
            if offset > 1_000_000:
                break
        return out

    @staticmethod
    def _looks_accepted(note: dict[str, Any]) -> bool:
        c = note.get("content") or {}
        decision = (_str_value(c.get("decision")) or "").lower()
        venue = (_str_value(c.get("venue")) or "").lower()
        if "accept" in decision:
            return True
        if venue and "submitted" not in venue and "withdrawn" not in venue:
            return True
        return False

    @staticmethod
    def note_to_record(note: dict[str, Any], *, venue: str, year: int) -> ConferencePaperRecord:
        c = note.get("content") or {}
        note_id = str(note.get("id") or note.get("forum") or note.get("number") or "unknown")
        title = _str_value(c.get("title")) or f"Untitled {venue.upper()} paper {note_id}"
        abstract = _str_value(c.get("abstract"))
        authors = _list_value(c.get("authors")) or _list_value(c.get("authorids"))
        keywords = _list_value(c.get("keywords")) or _list_value(c.get("TLDR"))
        html_url = f"https://openreview.net/forum?id={urllib.parse.quote(note_id)}"
        pdf_url = f"https://openreview.net/pdf?id={urllib.parse.quote(note_id)}"
        return ConferencePaperRecord(
            venue=venue.upper(),
            year=int(year),
            paper_id=note_id,
            title=title,
            authors=authors,
            abstract=abstract,
            html_url=html_url,
            pdf_url=pdf_url,
            keywords=keywords,
            publication_type=_str_value(c.get("venue")) or _str_value(c.get("decision")),
            source="openreview",
            raw={"openreview_note": note},
        )
