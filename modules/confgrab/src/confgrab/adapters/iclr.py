from typing import Any, Dict

from confgrab.model import PaperRecord
from .openreview import OpenReviewAdapter, value as _v


class ICLROpenReviewAdapter(OpenReviewAdapter):
    venue = "ICLR"
    first_year = 2013

    def _note_to_record(self, note: Dict[str, Any], *, year: int, venue: str = "ICLR") -> PaperRecord:
        nid = note.get("id") or note.get("note", {}).get("id") or ""
        content = note.get("content", {}) or {}

        title = _v(content.get("title")) or ""
        abstract = _v(content.get("abstract"))
        authors = _v(content.get("authors")) or []
        if isinstance(authors, str):
            authors = [a.strip() for a in authors.split(",") if a.strip()]

        keywords = _v(content.get("keywords")) or []
        if isinstance(keywords, str):
            keywords = [k.strip() for k in keywords.split(",") if k.strip()]

        doi = _v(content.get("doi"))
        arxiv = _v(content.get("arxiv")) or _v(content.get("arxiv_id")) or _v(content.get("arXiv")) or None

        html_url = f"https://openreview.net/forum?id={nid}" if nid else None
        pdf_url = f"https://openreview.net/pdf?id={nid}" if nid else None

        pub_type = None
        venue_field = _v(content.get("venue"))
        if venue_field:
            pub_type = "accepted" if "submitted" not in venue_field.lower() else "submitted"

        rec = PaperRecord(
            venue=venue,
            year=year,
            paper_id=nid or (html_url or f"{venue}-{year}-{title[:32]}"),
            title=title,
            authors=authors,
            abstract=abstract,
            html_url=html_url,
            pdf_url=pdf_url,
            doi=doi,
            arxiv_id=arxiv,
            keywords=keywords,
            publication_type=pub_type,
            source=self.source,
        )
        # Keep raw fields for future debugging
        rec.extra["openreview_invitation"] = note.get("invitation")
        rec.extra["openreview_domain"] = note.get("domain")
        return rec
