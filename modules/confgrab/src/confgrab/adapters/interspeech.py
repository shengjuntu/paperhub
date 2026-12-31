from __future__ import annotations
import os
from pathlib import Path
from typing import Iterable, List, Dict
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup  # optional; user can add in deps
from confgrab.fetch import FetchClient
from confgrab.model import PaperRecord

def make_index_url(year: int) -> str:
    return f"https://www.isca-archive.org/interspeech_{year}/index.html"

def _paper_key_from_url(u: str) -> str:
    path = urlparse(u).path
    base = os.path.basename(path)
    return base.replace(".html", "")

def _guess_pdf_url_from_html_url(html_url: str) -> str:
    return html_url[:-5] + ".pdf" if html_url.endswith(".html") else html_url

def parse_index_html(index_html: str, *, index_url: str) -> List[Dict]:
    soup = BeautifulSoup(index_html, "html.parser")
    current_section = "Unknown_Section"
    items: List[Dict] = []
    seen = set()
    body = soup.body or soup
    for el in body.descendants:
        if not getattr(el, "name", None):
            continue
        if el.name in ("h2","h3","h4"):
            txt = el.get_text(" ", strip=True)
            if txt:
                current_section = txt
        if el.name == "a" and el.has_attr("href"):
            href = el["href"]
            abs_url = urljoin(index_url, href)
            if not (abs_url.endswith(".html") and "_interspeech" in abs_url and "/interspeech_" in abs_url):
                continue
            if abs_url in seen:
                continue
            seen.add(abs_url)
            author_node = el.select_one("span.w3-text-theme")
            authors = []
            if author_node:
                authors = [a.strip() for a in author_node.get_text(" ",strip=True).split(",") if a.strip()]
                author_node.extract()
            title = el.get_text(" ", strip=True) or _paper_key_from_url(abs_url)
            pdf_url = _guess_pdf_url_from_html_url(abs_url)
            items.append({
                "paper_id": _paper_key_from_url(abs_url),
                "title": title,
                "authors": authors,
                "session": current_section,
                "html_url": abs_url,
                "pdf_url": pdf_url,
            })
    return items

class InterspeechAdapter:
    source = "isca_archive"
    venue = "Interspeech"

    def __init__(self, client: FetchClient):
        self.client = client

    def iter_papers(self, year: int) -> Iterable[PaperRecord]:
        index_url = make_index_url(year)
        html = self.client.get_text(index_url)
        items = parse_index_html(html, index_url=index_url)
        for it in items:
            rec = PaperRecord(
                venue=self.venue,
                year=year,
                paper_id=it["paper_id"],
                title=it.get("title",""),
                authors=it.get("authors",[]),
                html_url=it.get("html_url"),
                pdf_url=it.get("pdf_url"),
                source=self.source,
                extra={"session": it.get("session")},
            )
            yield rec
