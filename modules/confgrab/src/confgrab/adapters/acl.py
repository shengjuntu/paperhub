from __future__ import annotations
import re
from typing import Iterable, List, Optional, Tuple, Dict
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from confgrab.fetch import FetchClient
from confgrab.model import PaperRecord


_ACL_BASE = "https://aclanthology.org"


def _abs(u: str) -> str:
    return urljoin(_ACL_BASE + "/", u)


def _paper_id_from_url(url: str) -> str:
    # https://aclanthology.org/P19-1010/
    m = re.search(r"aclanthology\.org/([^/]+)/?", url)
    if m:
        return m.group(1)
    # fallback
    return re.sub(r"[^A-Za-z0-9]+", "_", url).strip("_")


def _event_id_from_url(url: str) -> str:
    # https://aclanthology.org/events/acl-2024/
    m = re.search(r"/events/([^/]+)/?", url)
    return m.group(1) if m else _paper_id_from_url(url)


def _extract_meta_all(soup: BeautifulSoup) -> Dict[str, List[str]]:
    metas: Dict[str, List[str]] = {}
    for m in soup.find_all("meta"):
        name = m.get("name") or m.get("property")
        if not name:
            continue
        content = (m.get("content") or "").strip()
        if not content:
            continue
        metas.setdefault(name, []).append(content)
    return metas


class ACLAnthologyAdapter:
    """
    ACL Anthology adapter (history-capable).

    Usage:
      - year > 0: fetch papers for that year (best-effort filtering by citation_year)
      - year == 0: fetch all years (full history)

    Notes:
      - Enumerates events from /events/ and selects those that match venue keyword.
      - Event pages contain links to paper detail pages; we parse those and then parse each paper.
      - ACL Anthology contains workshops and co-located events; this adapter aims to be inclusive,
        and tags `publication_type` / `booktitle` when available.
    """
    source = "acl_anthology"

    def __init__(self, client: FetchClient, venue: str = "ACL"):
        self.client = client
        self.venue = venue.upper()
        self.staged = {}

    def iter_papers(self, year: int) -> Iterable[PaperRecord]:
        # Enumerate event pages first
        for ev_url, ev_title in self._iter_event_pages():
            event_years = re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", ev_url)
            if year > 0 and event_years and str(year) not in event_years:
                continue

            for paper_url in self._iter_paper_urls_from_event(ev_url):
                try:
                    cached = self.staged.get(_paper_id_from_url(paper_url))
                    rec = PaperRecord(**cached) if cached else self._parse_paper_detail(paper_url)
                    # Filter by year if requested
                    if year and year > 0 and rec.year != year:
                        continue
                    yield rec
                except Exception as e:
                    # yield a failed record to preserve traceability
                    pid = _paper_id_from_url(paper_url)
                    yield PaperRecord(
                        venue=self.venue,
                        year=year if year > 0 else 0,
                        paper_id=pid,
                        html_url=paper_url,
                        status="failed",
                        error=repr(e),
                        source=self.source,
                    )

    def _iter_event_pages(self) -> Iterable[Tuple[str, str]]:
        events_url = _abs("/events/")
        html = self.client.polite_get(events_url).text
        soup = BeautifulSoup(html, "html.parser")

        # Event links live under /events/<slug>/
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not href.startswith("/events/"):
                continue
            title = a.get_text(" ", strip=True)
            if not title:
                continue
            slug = href.strip("/").split("/")[-1].lower()
            if self.venue.lower() not in slug.split("-"):
                continue
            url = _abs(href)
            if url in seen:
                continue
            seen.add(url)
            yield url, title

    def _iter_paper_urls_from_event(self, event_url: str) -> Iterable[str]:
        html = self.client.polite_get(event_url).text
        soup = BeautifulSoup(html, "html.parser")

        seen = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            # Paper pages: /P19-1010/  /2024.acl-long.123/ etc (newer ids)
            if not href.startswith("/"):
                continue
            if href.startswith("/events/"):
                continue
            # Skip obvious non-paper assets
            if any(href.endswith(suf) for suf in (".pdf", ".bib", ".txt", ".zip")):
                continue
            # A paper detail page usually has trailing slash and is not just root
            if href == "/" or href.count("/") < 2:
                continue

            # Keep only plausible anthology IDs: alnum + dots + dashes
            slug = href.strip("/")

            if slug.endswith(".0"):  # Volume front matter
                continue
            if not re.fullmatch(r"(?:[A-Za-z]\d{2}-\d+|\d{4}\.[a-zA-Z0-9_-]+\.\d+)", slug):
                continue

            url = _abs(href)
            if url in seen:
                continue
            seen.add(url)
            yield url

    def _parse_paper_detail(self, paper_url: str) -> PaperRecord:
        html = self.client.polite_get(paper_url).text
        soup = BeautifulSoup(html, "html.parser")
        meta = _extract_meta_all(soup)

        paper_id = _paper_id_from_url(paper_url)

        # Prefer citation_* meta tags
        title = (meta.get("citation_title", [""])[:1][0]).strip()
        if not title:
            # fallback: h2/h1
            h = soup.find(["h1", "h2"])
            title = h.get_text(" ", strip=True) if h else ""

        authors = meta.get("citation_author", [])
        if not authors:
            # fallback: author links
            authors = [a.get_text(" ", strip=True) for a in soup.select("p.lead a")]
        authors = [a for a in authors if a]

        abstract = None
        if "citation_abstract" in meta:
            abstract = meta["citation_abstract"][0].strip()
        if not abstract:
            abs_div = soup.select_one("#abstract") or soup.select_one("div#abstract") or soup.select_one("section#abstract")
            if abs_div:
                abstract = abs_div.get_text(" ", strip=True)

        date = (meta.get("citation_year") or meta.get("citation_publication_date")
                or meta.get("citation_date") or [paper_id])[0]
        year_match = re.match(r"(?:19|20)\d{2}", date)
        if not year_match:
            raise ValueError(f"ACL Anthology 题录缺少年份 {paper_url}")
        year_val = int(year_match[0])

        doi = meta.get("citation_doi", [None])[0]
        doi = doi.strip() if isinstance(doi, str) else None

        pdf_url = meta.get("citation_pdf_url", [None])[0]
        if isinstance(pdf_url, str) and pdf_url:
            pdf_url = pdf_url.strip()
            if pdf_url.startswith("/"):
                pdf_url = _abs(pdf_url)
        else:
            # Common pattern: https://aclanthology.org/<id>.pdf
            pdf_url = _abs(f"/{paper_id}.pdf")

        # bibtex: common pattern <id>.bib
        bibtex = None
        bib_url = _abs(f"/{paper_id}.bib")
        try:
            bibtex = self.client.polite_get(bib_url).text.strip()
        except Exception:
            bibtex = None

        booktitle = meta.get("citation_conference_title", [None])[0]
        if isinstance(booktitle, str):
            booktitle = booktitle.strip()

        pages = None
        fp = meta.get("citation_firstpage", [None])[0]
        lp = meta.get("citation_lastpage", [None])[0]
        if isinstance(fp, str) and fp and isinstance(lp, str) and lp:
            pages = f"{fp}-{lp}"

        # attachments (poster/appendix/etc): heuristic collect extra links
        attachments: List[Dict[str, str]] = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href.startswith("/"):
                continue
            if href.startswith("/events/"):
                continue
            if href.endswith(".pdf") and href != f"/{paper_id}.pdf":
                kind = a.get_text(" ", strip=True)[:32] or "attachment"
                attachments.append({"kind": kind, "url": _abs(href)})

        rec = PaperRecord(
            venue=self.venue,
            year=year_val,
            paper_id=paper_id,
            title=title,
            authors=authors,
            abstract=abstract,
            html_url=paper_url,
            pdf_url=pdf_url,
            doi=doi,
            booktitle=booktitle,
            pages=pages,
            bibtex=bibtex,
            attachments=attachments,
            source=self.source,
        )
        return rec
