"""Durable acquisition jobs. Items and progress are scoped to an individual run."""

import json
import time
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from litreview_runtime.db import utc_now
from . import conferences
from paperhub.vault import catalog
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["arxiv", "conference", "local", "zotero"]
    category: str = Field(default="cs.SD", pattern=r"^[A-Za-z][A-Za-z0-9.-]*$")
    first: date | None = None
    last: date | None = None
    venue: str = Field(
        default="interspeech",
        pattern=r"^(interspeech|acl|naacl|emnlp|iclr|neurips|custom-[0-9a-f]{20})$",
    )
    year: int = Field(default=2026, ge=1950, le=2200)
    accepted_only: bool = False
    download_pdf: bool = False
    root: str = ""
    recursive: bool = True
    hash_files: bool = True
    prepare_index: bool = False
    library_type: Literal["users", "groups"] = "users"
    library_id: str = Field(default="", pattern=r"^\d*$")
    collection: str = Field(default="", pattern=r"^[A-Z0-9]{0,8}$")

    @model_validator(mode="after")
    def check(self):
        if self.source == "arxiv" and (
            not self.first or not self.last or self.first > self.last
        ):
            raise ValueError("请填写有效的 arXiv 起止日期（UTC）")
        if self.source == "local" and not self.root.strip():
            raise ValueError("需要扫描目录")
        if self.source == "zotero" and (
            not self.library_id or len(self.collection) != 8
        ):
            raise ValueError("需要 Zotero 库编号和 8 位收藏夹 key")
        return self

    def params(self):
        fields = {
            "arxiv": ["category", "first", "last", "download_pdf"],
            "conference": ["venue", "year", "download_pdf", "accepted_only"],
            "local": ["root", "recursive", "hash_files", "prepare_index"],
            "zotero": ["library_type", "library_id", "collection"],
        }
        data = self.model_dump(mode="json", include={"source", *fields[self.source]})
        if self.source == "local":
            from pathlib import Path

            data["root"] = str(Path(self.root.strip()).expanduser().resolve())
        return data


def init(db):
    with db.connect() as c:
        c.executescript("""
          CREATE TABLE IF NOT EXISTS harvest_runs(
            id INTEGER PRIMARY KEY REFERENCES jobs(id), enumerated INTEGER DEFAULT 0,
            upstream_total INTEGER, remote_version INTEGER, unchanged INTEGER DEFAULT 0,
            attempt INTEGER DEFAULT 1, last_key TEXT);
          CREATE TABLE IF NOT EXISTS harvest_items(
            job INTEGER REFERENCES harvest_runs(id), key TEXT, title TEXT, payload TEXT NOT NULL,
            state TEXT DEFAULT 'pending', pdf TEXT DEFAULT 'not_requested', paper_id INTEGER,
            error TEXT, action TEXT, PRIMARY KEY(job,key));
          CREATE INDEX IF NOT EXISTS harvest_item_state ON harvest_items(job,state);
          CREATE TABLE IF NOT EXISTS harvest_refs(
            origin TEXT, key TEXT, paper_id INTEGER NOT NULL REFERENCES papers(id), fingerprint TEXT, snapshot_job INTEGER,
            file_id INTEGER REFERENCES paper_files(id), file_version TEXT, PRIMARY KEY(origin,key));
          CREATE TABLE IF NOT EXISTS zotero_collections(scope TEXT PRIMARY KEY, version INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS zotero_seeds(scope TEXT,key TEXT,paper_id INTEGER REFERENCES papers(id),
            date_added TEXT, PRIMARY KEY(scope,key));
          CREATE TABLE IF NOT EXISTS harvest_schedules(id INTEGER PRIMARY KEY, params TEXT NOT NULL,
            hours INTEGER NOT NULL, next_due INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1);
        """)
        c.execute("BEGIN IMMEDIATE")
        db._ensure_column(c, "harvest_items", "recorded_at", "TEXT")
        from paperhub.inbox import init as init_inbox

        init_inbox(c)
    catalog.init(db)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        conferences.init(db, c)


def enqueue(c, params):
    if params["source"] == "conference":
        params = conferences.resolve(c, params)
        active = conferences.edition(c, params, active=True)
        if active:
            return active["id"]
    params = catalog.register(c, params)
    body = json.dumps(params, sort_keys=True, ensure_ascii=False)
    row = c.execute(
        """SELECT j.id FROM jobs j JOIN harvest_runs h ON h.id=j.id
                       WHERE j.status IN ('pending','running') AND j.input_json=? LIMIT 1""",
        (body,),
    ).fetchone()
    if row:
        return row[0]
    jid = c.execute(
        "INSERT INTO jobs(kind,status,input_json,created_at) VALUES(?,'pending',?,?)",
        ("collect_" + params["source"], body, utc_now()),
    ).lastrowid
    c.execute("INSERT INTO harvest_runs(id) VALUES(?)", (jid,))
    c.execute(
        "INSERT INTO vault_runs(job,source) VALUES(?,?)", (jid, params.get("source_id"))
    )
    return jid


def submit(db, request):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        return enqueue(c, request.params())


def tick(db, now=None):
    """Keep the earliest unsubmitted UTC date across downtime."""
    now = int(time.time()) if now is None else now
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        catalog.tick(c, now, enqueue)
        for s in c.execute(
            "SELECT * FROM harvest_schedules WHERE enabled=1 AND next_due<=?", (now,)
        ).fetchall():
            p = json.loads(s["params"])
            if p["source"] == "local":
                p = catalog.register(c, p)
                if not c.execute(
                    "SELECT enabled FROM vault_sources WHERE id=?", (p["source_id"],)
                ).fetchone()[0]:
                    c.execute(
                        "UPDATE harvest_schedules SET next_due=? WHERE id=?",
                        (now + s["hours"] * 3600, s["id"]),
                    )
                    continue
            if p["source"] == "arxiv":
                yesterday = datetime.fromtimestamp(
                    now, timezone.utc
                ).date() - timedelta(days=1)
                first = date.fromisoformat(p["first"])
                if first <= yesterday:
                    end = min(first + timedelta(days=6), yesterday)
                    enqueue(c, {**p, "last": end.isoformat()})
                    p["first"] = (end + timedelta(days=1)).isoformat()
                    p["last"] = p["first"]
                catch_up = date.fromisoformat(p["first"]) <= yesterday
            else:
                enqueue(c, p)
                catch_up = False
            c.execute(
                "UPDATE harvest_schedules SET next_due=?,params=? WHERE id=?",
                (now + (1 if catch_up else s["hours"] * 3600), json.dumps(p), s["id"]),
            )


def retry(db, jid):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        run = c.execute(
            "SELECT j.status,h.enumerated,j.kind,j.input_json FROM jobs j JOIN harvest_runs h ON h.id=j.id WHERE j.id=?",
            (jid,),
        ).fetchone()
        if not run or run["status"] not in ("partial", "failed"):
            raise ValueError("只可重试失败或部分成功的采集任务")
        if run["kind"] == "collect_conference" and conferences.edition(
            c, json.loads(run["input_json"]), active=True
        ):
            raise ValueError("同一会议已有任务")
        c.execute(
            "UPDATE harvest_items SET state='pending',error=NULL,pdf=CASE WHEN pdf='failed' THEN 'pending' ELSE pdf END WHERE job=? AND state='failed'",
            (jid,),
        )
        c.execute("UPDATE harvest_runs SET attempt=attempt+1 WHERE id=?", (jid,))
        c.execute(
            "UPDATE jobs SET status='pending',error_msg=NULL,finished_at=NULL WHERE id=?",
            (jid,),
        )


def jobs(db, jid=None, limit=50, offset=0):
    with db.connect() as c:
        rows = c.execute(
            """SELECT j.id,j.status,j.created_at,j.started_at,j.finished_at,j.error_msg,j.input_json,
            h.attempt,h.last_key,h.enumerated,h.upstream_total,h.unchanged,h.remote_version,h.skipped_pdf,j.result_json
            FROM jobs j JOIN harvest_runs h ON j.id=h.id WHERE (? IS NULL OR j.id=?)
            ORDER BY j.id DESC LIMIT ? OFFSET ?""",
            (jid, jid, limit, offset),
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["params"] = json.loads(d.pop("input_json"))
            counts = dict(
                c.execute(
                    "SELECT state,count(*) FROM harvest_items WHERE job=? GROUP BY state",
                    (r["id"],),
                )
            )
            skipped = d["skipped_pdf"]
            summary = json.loads(d.pop("result_json") or "{}")
            d.update(
                found=sum(counts.values()) + skipped,
                done=counts.get("done", 0) + skipped,
                failed=counts.get("failed", 0),
                skipped_pdf=summary.get("skipped_pdf", skipped),
                checked_pdf=summary.get("checked_pdf"),
            )
            result.append(d)
        return result


def arxiv_coverage(db, category, first, last):
    """Union verified discovery ranges. Pending or incomplete discovery never covers a day."""
    intervals = []
    with db.connect() as c:
        runs = c.execute(
            """SELECT j.id,j.input_json FROM harvest_runs h JOIN jobs j ON j.id=h.id
            WHERE j.kind='collect_arxiv' AND h.enumerated=1 AND json_extract(j.input_json,'$.category')=?
            AND json_extract(j.input_json,'$.first')<=? AND json_extract(j.input_json,'$.last')>=?
            AND j.status IN ('partial','success','failed')
            AND NOT EXISTS (SELECT 1 FROM harvest_items i WHERE i.job=h.id AND i.paper_id IS NULL)
            ORDER BY json_extract(j.input_json,'$.first'),j.id""",
            (category, last.isoformat(), first.isoformat()),
        )
        for row in runs:
            p = json.loads(row["input_json"])
            low = max(first, date.fromisoformat(p["first"])).toordinal()
            high = min(last, date.fromisoformat(p["last"])).toordinal()
            if intervals and low <= intervals[-1][1] + 1:
                intervals[-1][1] = max(high, intervals[-1][1])
            else:
                intervals.append([low, high])

    def interval(a, b):
        return {
            "first": date.fromordinal(a).isoformat(),
            "last": date.fromordinal(b).isoformat(),
        }

    gaps = []
    cursor = first.toordinal()
    for low, high in intervals:
        if cursor < low:
            gaps.append(interval(cursor, low - 1))
        cursor = high + 1
    if cursor <= last.toordinal():
        gaps.append(interval(cursor, last.toordinal()))
    return {
        "category": category,
        "covered": [interval(*i) for i in intervals],
        "missing": gaps,
    }
