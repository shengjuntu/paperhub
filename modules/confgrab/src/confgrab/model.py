from __future__ import annotations
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

@dataclass
class PaperRecord:
    venue: str
    year: int
    paper_id: str

    title: str = ""
    authors: List[str] = field(default_factory=list)
    abstract: Optional[str] = None

    html_url: Optional[str] = None
    pdf_url: Optional[str] = None

    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    keywords: List[str] = field(default_factory=list)

    publication_type: Optional[str] = None
    booktitle: Optional[str] = None
    pages: Optional[str] = None
    month: Optional[str] = None
    bibtex: Optional[str] = None
    attachments: List[Dict[str, str]] = field(default_factory=list)

    source: str = ""
    crawl_ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: str = "new"
    error: Optional[str] = None

    pdf_path: Optional[str] = None
    pdf_sha256: Optional[str] = None
    pdf_bytes: Optional[int] = None

    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
