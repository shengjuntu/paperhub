from __future__ import annotations

import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Iterable

from .models import Paper

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV = "{http://arxiv.org/schemas/atom}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"


@dataclass(slots=True)
class ArxivQueryResult:
    papers: list[Paper]
    total_results: int | None
    start_index: int | None
    items_per_page: int | None
    query_url: str


def _text(elem: ET.Element | None) -> str | None:
    if elem is None or elem.text is None:
        return None
    return re.sub(r"\s+", " ", elem.text).strip()


def _arxiv_id_from_abs_url(url: str) -> tuple[str, str]:
    # Examples:
    #   http://arxiv.org/abs/2605.04897v1
    #   http://arxiv.org/abs/math/0309136v1
    tail = url.rstrip("/").split("/abs/", 1)[-1] if "/abs/" in url else url.rstrip("/").rsplit("/", 1)[-1]
    m = re.match(r"(?P<base>.+?)v(?P<version>\d+)$", tail)
    if m:
        return m.group("base"), f"v{m.group('version')}"
    return tail, ""


class ArxivClient:
    BASE_URL = "https://export.arxiv.org/api/query"

    def __init__(self, user_agent: str | None = None, timeout_sec: float = 30.0):
        self.user_agent = user_agent or "litreview-runtime/0.2.1 (local research tool; contact: none)"
        self.timeout_sec = timeout_sec

    @staticmethod
    def category_query(categories: Iterable[str]) -> str:
        cats = [c.strip() for c in categories if c.strip()]
        if not cats:
            raise ValueError("at least one arXiv category is required")
        return " OR ".join(f"cat:{c}" for c in cats)

    def search(
        self,
        *,
        search_query: str,
        start: int = 0,
        max_results: int = 50,
        sort_by: str = "submittedDate",
        sort_order: str = "descending",
    ) -> ArxivQueryResult:
        params = {
            "search_query": search_query,
            "start": str(start),
            "max_results": str(max_results),
            "sortBy": sort_by,
            "sortOrder": sort_order,
        }
        url = f"{self.BASE_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:  # nosec - trusted arXiv endpoint from config
            data = resp.read()
        return self.parse_feed(data, query_url=url)

    def paged_search(
        self,
        *,
        search_query: str,
        max_results: int,
        page_size: int = 50,
        delay_sec: float = 3.0,
        sort_by: str = "submittedDate",
        sort_order: str = "descending",
    ) -> list[Paper]:
        papers: list[Paper] = []
        start = 0
        first = True
        while len(papers) < max_results:
            if not first and delay_sec > 0:
                time.sleep(delay_sec)
            first = False
            size = min(page_size, max_results - len(papers))
            result = self.search(
                search_query=search_query,
                start=start,
                max_results=size,
                sort_by=sort_by,
                sort_order=sort_order,
            )
            if not result.papers:
                break
            papers.extend(result.papers)
            start += len(result.papers)
            if result.total_results is not None and start >= result.total_results:
                break
        return papers

    @staticmethod
    def parse_feed(data: bytes | str, query_url: str = "") -> ArxivQueryResult:
        root = ET.fromstring(data)
        total = _text(root.find(f"{OPENSEARCH}totalResults"))
        start_index = _text(root.find(f"{OPENSEARCH}startIndex"))
        items_per_page = _text(root.find(f"{OPENSEARCH}itemsPerPage"))
        papers: list[Paper] = []
        for entry in root.findall(f"{ATOM}entry"):
            paper = ArxivClient._parse_entry(entry)
            papers.append(paper)
        return ArxivQueryResult(
            papers=papers,
            total_results=int(total) if total and total.isdigit() else None,
            start_index=int(start_index) if start_index and start_index.isdigit() else None,
            items_per_page=int(items_per_page) if items_per_page and items_per_page.isdigit() else None,
            query_url=query_url,
        )

    @staticmethod
    def _parse_entry(entry: ET.Element) -> Paper:
        abs_url = _text(entry.find(f"{ATOM}id")) or ""
        source_id, version = _arxiv_id_from_abs_url(abs_url)
        title = _text(entry.find(f"{ATOM}title")) or ""
        abstract = _text(entry.find(f"{ATOM}summary")) or ""
        authors = [_text(a.find(f"{ATOM}name")) or "" for a in entry.findall(f"{ATOM}author")]
        authors = [a for a in authors if a]
        published_at = _text(entry.find(f"{ATOM}published"))
        updated_at = _text(entry.find(f"{ATOM}updated"))

        primary_elem = entry.find(f"{ARXIV}primary_category")
        primary_category = primary_elem.attrib.get("term") if primary_elem is not None else None
        categories: list[str] = []
        for cat in entry.findall(f"{ATOM}category"):
            term = cat.attrib.get("term")
            if term and term not in categories:
                categories.append(term)
        if primary_category and primary_category not in categories:
            categories.insert(0, primary_category)

        pdf_url = None
        html_url = abs_url or None
        for link in entry.findall(f"{ATOM}link"):
            href = link.attrib.get("href")
            if not href:
                continue
            link_type = link.attrib.get("type", "")
            title_attr = link.attrib.get("title", "")
            rel = link.attrib.get("rel", "")
            if link_type == "application/pdf" or title_attr == "pdf":
                pdf_url = href.replace("http://arxiv.org/", "https://arxiv.org/", 1) if href.startswith("http://arxiv.org/") else href
            elif rel == "alternate" and not html_url:
                html_url = href

        comment = _text(entry.find(f"{ARXIV}comment"))
        journal_ref = _text(entry.find(f"{ARXIV}journal_ref"))
        doi = _text(entry.find(f"{ARXIV}doi"))

        raw = {
            "abs_url": abs_url,
            "links": [dict(link.attrib) for link in entry.findall(f"{ATOM}link")],
        }
        return Paper(
            source="arxiv",
            source_id=source_id,
            version=version,
            title=title,
            abstract=abstract,
            authors=authors,
            primary_category=primary_category,
            categories=categories,
            published_at=published_at,
            updated_at=updated_at,
            pdf_url=pdf_url,
            html_url=html_url,
            comment=comment,
            journal_ref=journal_ref,
            doi=doi,
            raw=raw,
        )
