"""Paper-level recovery report. Only byte-verified downloads enter the timeline."""

import json
import sqlite3
from collections import Counter
from typing import Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field

from . import browsers, downloads


class History(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    name: str = Field("", max_length=140)
    browser: Literal["auto", "Chrome", "Edge", "Chromium", "Firefox"] = "auto"


# A scoped paper is represented once per distinct PDF version, regardless of copies
# or number of rescans. A root restricts library membership, not historic target paths.
SCOPE = """WITH scope AS (
    SELECT e.paper_id, e.sha, max(e.id) AS location
    FROM vault_events e JOIN papers p ON p.id=e.paper_id
    WHERE (:sid IS NULL OR e.source=:sid) GROUP BY e.paper_id,e.sha
)"""

REPORT = (
    SCOPE
    + """, links AS (
    SELECT s.paper_id, s.location, t.event, t.method, d.completed,
        CASE WHEN t.method IN ('hash','paperhub') THEN 1 ELSE 0 END AS verified,
        CASE WHEN t.method='mismatch' OR (t.event IS NOT NULL AND
            EXISTS(SELECT 1 FROM time_evidence x WHERE x.event=t.event AND x.sha!=t.sha))
            THEN 1 ELSE 0 END AS conflict
    FROM scope s LEFT JOIN time_evidence t ON s.sha=t.sha
    LEFT JOIN download_events d ON t.event=d.id
), by_paper AS (
    SELECT paper_id, max(location) AS location,
        min(CASE WHEN verified=1 THEN completed END) AS first_download,
        max(CASE WHEN verified=1 THEN completed END) AS last_download,
        sum(verified) AS confirmed_events, count(distinct event) AS evidence_count,
        CASE WHEN max(verified)=1 THEN 'confirmed' WHEN max(conflict)=1 THEN 'conflict'
            WHEN count(event)>0 THEN 'candidate' ELSE 'unknown' END AS status
    FROM links GROUP BY paper_id
)
SELECT b.*,p.title,e.original FROM by_paper b JOIN papers p ON p.id=b.paper_id
    JOIN vault_events e ON e.id=b.location
    WHERE (:q='' OR instr(lower(p.title),lower(:q)) OR EXISTS(
       SELECT 1 FROM vault_events v WHERE v.paper_id=b.paper_id AND instr(lower(v.original),lower(:q))
       AND (:sid IS NULL OR v.source=:sid)))
    ORDER BY b.paper_id DESC"""
)


def verified(c, sid, browser):
    sql = (
        SCOPE
        + """SELECT s.paper_id,p.title,p.source,d.id AS event_id,d.completed,d.browser,
        d.target,d.url,t.method,s.location FROM scope s
        JOIN time_evidence t ON t.sha=s.sha JOIN download_events d ON d.id=t.event
        JOIN papers p ON p.id=s.paper_id
        WHERE t.method IN ('hash','paperhub') AND (:browser='' OR d.browser=:browser)
        ORDER BY d.completed,d.id,s.paper_id"""
    )
    return c.execute(sql, dict(sid=sid, browser=browser))


def report(c, sid, status, q, page):
    counts = dict(confirmed=0, conflict=0, candidate=0, unknown=0)
    items, total = [], 0
    for row in c.execute(REPORT, dict(sid=sid, q=q.strip())):
        counts[row["status"]] += 1
        if status == "all" or row["status"] == status:
            if (page - 1) * 25 <= total < page * 25:
                items.append(dict(row))
            total += 1
    return dict(counts=counts, papers=sum(counts.values()), total=total, items=items, page=page)


def details(c, paper_id, sid):
    args = dict(pid=paper_id, sid=sid)
    locations = [
        dict(r)
        for r in c.execute(
            """SELECT e.id,e.original,e.sha,e.device,e.current,e.captured,
        json_extract(e.evidence,'$.original_created_at') AS created,
        json_extract(e.evidence,'$.original_modified_at') AS modified
        FROM vault_events e WHERE e.paper_id=:pid AND (:sid IS NULL OR e.source=:sid)
        ORDER BY e.current DESC,e.id DESC""",
            args,
        )
    ]
    if not locations:
        raise HTTPException(404, "该范围内没有这篇论文的托管记录")
    events = [
        dict(r)
        for r in c.execute(
            """SELECT d.id,d.browser,d.target,d.started,d.completed,
        d.size,d.url,d.referrer,t.sha,t.method,d.digest,
        (SELECT group_concat(s.name,' / ') FROM download_origins o
            JOIN download_sources s ON s.id=o.source WHERE o.event=d.id) AS profiles,
        (SELECT count(*) FROM time_evidence x WHERE x.event=d.id) AS matches
        FROM time_evidence t JOIN download_events d ON d.id=t.event
        WHERE t.sha IN (SELECT sha FROM vault_events WHERE paper_id=:pid AND (:sid IS NULL OR source=:sid))
        ORDER BY d.completed,d.id""",
            args,
        )
    ]
    return dict(locations=locations, events=events)


def mount(app, db):
    base = "/v1/downloads"

    @app.get(base + "/discover")
    def discover():
        return {"items": browsers.discover()}

    @app.post(base + "/import")
    def import_one(req: History):
        try:
            return downloads.import_history(db, req.path, req.browser, req.name)
        except sqlite3.OperationalError as exc:
            raise HTTPException(503, "工作区写入失败，请检查磁盘空间及是否仍有扫描任务，再重试。") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(base + "/sources")
    def sources():
        with db.connect() as c:
            c.execute("BEGIN")
            items = [
                dict(dict(r), summary=json.loads(r["summary"]))
                for r in c.execute(
                    "SELECT id,path,name,browser,imported,summary FROM download_sources ORDER BY imported DESC,id DESC"
                )
            ]
            roots = [dict(r) for r in c.execute("SELECT id,name,root FROM vault_sources ORDER BY id")]
            return dict(items=items, roots=roots)

    @app.get(base + "/analysis")
    def analysis(
        sid: int | None = None,
        status: Literal["all", "confirmed", "candidate", "conflict", "unknown"] = "all",
        q: str = Query("", max_length=200),
        page: int = Query(1, ge=1),
    ):
        with db.connect() as c:
            c.execute("BEGIN")
            result = report(c, sid, status, q, page)
            if q.strip():
                return result
            by_browser = Counter()
            seen = set()
            for r in verified(c, sid, ""):
                if r["event_id"] not in seen:
                    seen.add(r["event_id"])
                    by_browser[r["browser"]] += 1
            return dict(result, events=len(seen), by_browser=by_browser)

    @app.get(base + "/papers/{paper_id}")
    def paper_events(paper_id: int, sid: int | None = None):
        with db.connect() as c:
            c.execute("BEGIN")
            return details(c, paper_id, sid)
