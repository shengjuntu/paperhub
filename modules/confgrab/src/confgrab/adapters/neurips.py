from typing import Any, Dict

from confgrab.model import PaperRecord
from .openreview import OpenReviewAdapter, value as _v


class NeurIPSOpenReviewAdapter(OpenReviewAdapter):
    venue = "NeurIPS"
    first_year = 2019

    def _note_to_record(self, note: Dict[str, Any], *, year: int) -> PaperRecord:
        note_id = note.get("id") or note.get("_id") or note.get("forum") or ""
        content = note.get("content", {}) or {}

        title = _v(content.get("title")) or ""
        abstract = _v(content.get("abstract"))
        keywords = _v(content.get("keywords")) or []
        if isinstance(keywords, str):
            keywords = [keywords]
        if not isinstance(keywords, list):
            keywords = []

        authors = _v(content.get("authors")) or []
        if isinstance(authors, str):
            authors = [authors]
        if not isinstance(authors, list):
            authors = []

        # Some OpenReview notes store author names in 'authorids' etc. Keep extras.
        doi = _v(content.get("doi"))
        arxiv_id = _v(content.get("arxiv_id")) or _v(content.get("arxiv"))
        venue_field = _v(content.get("venue"))
        decision = _v(content.get("decision"))

        html_url = f"https://openreview.net/forum?id={note_id}" if note_id else None
        pdf_url = f"https://openreview.net/pdf?id={note_id}" if note_id else None

        rec = PaperRecord(
            venue=self.venue,
            year=year,
            paper_id=note_id or html_url or "",
            title=title,
            authors=authors,
            abstract=abstract,
            html_url=html_url,
            pdf_url=pdf_url,
            doi=doi,
            arxiv_id=arxiv_id,
            keywords=keywords,
            publication_type=self.track,
            source=self.source,
            extra={
                "openreview_venueid": f"NeurIPS.cc/{year}/{self.track}",
                "venue_field": venue_field,
                "decision": decision,
            },
        )
        return rec
