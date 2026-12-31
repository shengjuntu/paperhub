"""BM25 over one consistent workspace read transaction."""

from __future__ import annotations

import math
import re
import sqlite3
import time
from typing import Any

from . import tokenizer
from ..storage import readonly

K1 = 1.5
B = 0.75
_SNIPPET_CHARS = 420


def _log1p(x: float) -> float:
    return math.log(1.0 + x)


class SearchEngine:
    def __init__(self, index_db: str):
        self._index_db = index_db
        self._idx: sqlite3.Connection | None = None
        self._meta: dict[str, str] = {}
        self._avgdl = 1.0
        self._N = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self._idx is not None:
            self._idx.close()

    @property
    def connection(self):
        self._connect()
        return self._idx

    def _connect(self) -> None:
        if self._idx is None:
            self._idx = readonly(self._index_db)
            self._idx.execute("BEGIN")
            self._idx.row_factory = sqlite3.Row
        if not self._meta:
            for r in self._idx.execute("SELECT key, value FROM meta"):
                self._meta[r["key"]] = r["value"]
            self._N = int(self._meta.get("N", 0) or 0)
            self._avgdl = float(self._meta.get("avgdl", 1.0) or 1.0)

    def search(
        self, query, page=1, page_size=20, cluster=None, year_from=None, year_to=None
    ) -> dict[str, Any]:
        start_time = time.perf_counter()
        self._connect()
        terms = list(dict.fromkeys(tokenizer.tokenize(query)))[:100]
        if not terms:
            return {
                "query": query,
                "total": 0,
                "page": page,
                "page_size": page_size,
                "results": [],
                "terms": [],
                "took_ms": round((time.perf_counter() - start_time) * 1000, 2),
            }

        ph = ",".join("?" * len(terms))
        df_rows = {
            r["term"]: r["df"]
            for r in self._idx.execute(f"SELECT term, df FROM terms WHERE term IN ({ph})", terms)
        }
        active_terms = [t for t in terms if t in df_rows]
        if not active_terms:
            return {
                "query": query,
                "total": 0,
                "page": page,
                "page_size": page_size,
                "results": [],
                "terms": terms,
                "took_ms": round((time.perf_counter() - start_time) * 1000, 2),
            }

        candidates = set()
        term_tf: dict[str, dict[int, int]] = {}
        for term in active_terms:
            rows = self._idx.execute("SELECT docid, tf FROM postings WHERE term=?", (term,))
            post = {r["docid"]: r["tf"] for r in rows}
            term_tf[term] = post
            candidates.update(post)

        docids = list(candidates)
        dl_map: dict[int, int] = {}
        for i in range(0, len(docids), 500):
            chunk = docids[i : i + 500]
            ph2 = ",".join("?" * len(chunk))
            for r in self._idx.execute(f"SELECT docid, doclen FROM docstats WHERE docid IN ({ph2})", chunk):
                dl_map[r["docid"]] = r["doclen"]

        bm25: dict[int, float] = {}
        for docid in docids:
            dl = dl_map.get(docid, int(self._avgdl))
            s = 0.0
            for term in active_terms:
                tf = term_tf[term].get(docid, 0)
                if tf == 0:
                    continue
                df = df_rows[term]
                idf = _log1p((self._N - df + 0.5) / (df + 0.5))
                norm = K1 * (1 - B + B * dl / self._avgdl)
                s += idf * (tf * (K1 + 1)) / (tf + norm)
            bm25[docid] = s

        docinfo = self._doc_info(docids)
        filtered = []
        for docid, score in bm25.items():
            info = docinfo.get(docid)
            if info is None:
                continue
            if cluster is not None:
                try:
                    if int(info["cluster"]) != int(cluster):
                        continue
                except (TypeError, ValueError):
                    continue
            y = info.get("year")
            if year_from and (not y or y < year_from):
                continue
            if year_to and (not y or y > year_to):
                continue
            filtered.append((docid, score, info))

        filtered.sort(key=lambda x: (-x[1], x[0]))
        total = len(filtered)
        start = (page - 1) * page_size
        page_items = filtered[start : start + page_size]

        results = []
        for docid, score, info in page_items:
            results.append(
                {
                    "id": docid,
                    "filename": info["filename"],
                    "path": info["path"],
                    "pages": info["pages"],
                    "size_mb": round(info["size_bytes"] / 1048576, 1),
                    "year": info.get("year"),
                    "cluster": info.get("cluster"),
                    "score": round(float(score), 2),
                    "snippet": self._make_snippet(docid, active_terms),
                }
            )
        return {
            "query": query,
            "total": total,
            "page": page,
            "page_size": page_size,
            "results": results,
            "terms": active_terms,
            "took_ms": round((time.perf_counter() - start_time) * 1000, 2),
        }

    def _doc_info(self, docids):
        out = {}
        for i in range(0, len(docids), 500):
            chunk = docids[i : i + 500]
            ph = ",".join("?" * len(chunk))
            for r in self._idx.execute(
                f"SELECT id, filename, path, pages, size_bytes,cluster,year FROM docs WHERE id IN ({ph})",
                chunk,
            ):
                out[r["id"]] = {
                    "filename": r["filename"],
                    "path": r["path"],
                    "pages": r["pages"],
                    "size_bytes": r["size_bytes"],
                    "cluster": r["cluster"],
                    "year": r["year"],
                }
        return out

    @staticmethod
    def _extract_year(filename):
        m = re.match(r"(\d{2})(0[1-9]|1[012])\.\d{4,5}", filename)
        return 2000 + int(m.group(1)) if m else None

    def _make_snippet(self, docid, terms):
        r = self._idx.execute("SELECT text FROM docs WHERE id=?", (docid,)).fetchone()
        if not r or not r["text"]:
            return ""
        text = r["text"]
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        text = "\n".join(lines)
        lowered = text.lower()
        best = -1
        for t in terms:
            idx = lowered.find(t.lower())
            if idx >= 0 and (best < 0 or idx < best):
                best = idx
        if best < 0:
            return text[:_SNIPPET_CHARS]
        half = _SNIPPET_CHARS // 2
        s = max(0, best - half)
        snippet = text[s : s + _SNIPPET_CHARS]
        if s > 0:
            snippet = "…" + snippet
        if s + _SNIPPET_CHARS < len(text):
            snippet += "…"
        for t in terms:
            snippet = re.sub(
                re.escape(t), lambda m: f"<mark>{m.group(0)}</mark>", snippet, flags=re.IGNORECASE
            )
        return snippet
