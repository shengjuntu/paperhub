"""Paper-level mailbox over collection identities, file attachments and review decisions."""

import json
from typing import Literal

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field
from litreview_runtime.db import utc_now

from paperhub.harvest import store as harvest
from paperhub.harvest.pdf import valid_pdf
from paperhub.reviews import store as reviews


def init(c):
    migrate = not c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_conference'"
    ).fetchone()
    c.execute("""CREATE TABLE IF NOT EXISTS inbox_conference(
        year INTEGER NOT NULL, key TEXT NOT NULL, paper INTEGER NOT NULL REFERENCES papers(id),
        session TEXT NOT NULL, pdf_url TEXT, PRIMARY KEY(year,key))""")
    c.execute(
        "CREATE INDEX IF NOT EXISTS inbox_conference_paper ON inbox_conference(paper)"
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS inbox_files ON paper_files(paper_id,file_type)"
    )
    if not migrate:
        return
    c.execute("""INSERT OR IGNORE INTO inbox_conference(year,key,paper,session,pdf_url)
        SELECT json_extract(src,'$.year'),key,paper_id,
               coalesce(nullif(json_extract(src,'$.extra.session'),''),'Unknown_Section'),json_extract(src,'$.pdf_url')
        FROM (SELECT r.key,r.paper_id,coalesce(i.payload,p.raw_json) src FROM harvest_refs r
        JOIN papers p ON p.id=r.paper_id LEFT JOIN harvest_items i ON i.job=r.snapshot_job AND i.key=r.key
        WHERE r.origin='confgrab:interspeech') WHERE json_extract(src,'$.year') IS NOT NULL""")
    c.execute("""INSERT OR IGNORE INTO inbox_conference(year,key,paper,session,pdf_url)
        SELECT json_extract(raw_json,'$.year'), json_extract(raw_json,'$.paper_id'), id,
               coalesce(nullif(json_extract(raw_json,'$.extra.session'),''),'Unknown_Section'),pdf_url
        FROM papers WHERE source='confgrab' AND json_valid(raw_json)
        AND lower(json_extract(raw_json,'$.venue'))='interspeech'
        AND json_extract(raw_json,'$.year') IS NOT NULL AND json_extract(raw_json,'$.paper_id') IS NOT NULL""")


def record(c, key, pid, raw):
    c.execute(
        """INSERT INTO inbox_conference(year,key,paper,session,pdf_url) VALUES(?,?,?,?,?)
        ON CONFLICT(year,key) DO UPDATE SET paper=excluded.paper,session=CASE WHEN excluded.session='Unknown_Section' THEN inbox_conference.session ELSE excluded.session END,pdf_url=coalesce(excluded.pdf_url,inbox_conference.pdf_url)""",
        (
            raw["year"],
            key,
            pid,
            (raw.get("extra") or {}).get("session") or "Unknown_Section",
            raw.get("pdf_url"),
        ),
    )


READY = """(SELECT f.id FROM paper_files f WHERE f.paper_id=p.id AND f.file_type='pdf'
            AND pdf_ready(disk_path(f.path,f.managed_rel),f.size_bytes) ORDER BY f.id LIMIT 1)"""


def ready_file(c, pid):
    for row in c.execute(
        "SELECT id,disk_path(path,managed_rel) path,size_bytes FROM paper_files WHERE paper_id=? AND file_type='pdf' ORDER BY id",
        (pid,),
    ):
        if valid_pdf(row["path"], row["size_bytes"]):
            return row["id"]
    return None


class Action(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    action: Literal["read", "unread", "star", "unstar", "topic"]
    topic: int | None = None


class Repair(BaseModel):
    year: int = Field(ge=1950, le=2200)
    session: str = ""


def mount(app, db):
    @app.get("/v1/inbox")
    def inbox(
        year: int | None = None,
        session: str = "",
        q: str = "",
        view: Literal["all", "unread", "starred", "ready", "missing"] = "all",
        page: int = Query(1, ge=1),
        size: int = Query(40, ge=1, le=100),
    ):
        with db.connect() as c:
            c.execute("BEGIN")
            c.create_function("pdf_ready", 2, valid_pdf)
            editions = [
                dict(r)
                for r in c.execute(
                    "SELECT year,count(DISTINCT paper) total FROM inbox_conference GROUP BY year ORDER BY year DESC"
                )
            ]
            sessions = []
            if year is not None:
                sessions = [
                    dict(r)
                    for r in c.execute(
                        """SELECT session,count(DISTINCT paper) total FROM inbox_conference
                      WHERE year=? GROUP BY session ORDER BY session""",
                        (year,),
                    )
                ]
            clauses = []
            args = []
            if year is not None:
                clauses.append(
                    "EXISTS (SELECT 1 FROM inbox_conference e WHERE e.paper=p.id AND e.year=? AND (?='' OR e.session=?))"
                )
                args.extend([year, session, session])
            if q.strip():
                clauses.append(
                    "instr(lower(p.title||' '||p.authors_json||' '||coalesce(p.abstract,'')||' '||p.source_id),lower(?))>0"
                )
                args.append(q.strip())
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            base = (
                """WITH scoped AS (SELECT p.id,p.title,p.source,p.created_at,p.authors_json,
              substr(coalesce(p.abstract,''),1,220) snippet,
              EXISTS(SELECT 1 FROM paper_marks m WHERE m.paper_id=p.id AND label='favorite') starred,
              EXISTS(SELECT 1 FROM paper_marks m WHERE m.paper_id=p.id AND label='inbox_read') seen,
              """
                + READY
                + " file_id FROM papers p"
                + where
                + ") "
            )
            counts = dict(
                c.execute(
                    base
                    + """SELECT count(*) total,count(CASE WHEN seen=0 THEN 1 END) unread,
                count(CASE WHEN starred=1 THEN 1 END) starred,count(CASE WHEN file_id IS NULL THEN 1 END) missing FROM scoped""",
                    args,
                ).fetchone()
            )
            counts["ready"] = counts["total"] - counts["missing"]
            cond = {
                "all": "1",
                "starred": "starred=1",
                "unread": "seen=0",
                "missing": "file_id IS NULL",
                "ready": "file_id IS NOT NULL",
            }[view]
            n = counts["total" if view == "all" else view]
            page = min(page, max(1, (n + size - 1) // size))
            rows = c.execute(
                base
                + "SELECT * FROM scoped WHERE "
                + cond
                + " ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                (*args, size, (page - 1) * size),
            )
            items = []
            for row in rows:
                item = dict(row)
                item["authors"] = json.loads(item.pop("authors_json"))
                item["sessions"] = [
                    dict(s)
                    for s in c.execute(
                        "SELECT DISTINCT year,session FROM inbox_conference WHERE paper=? ORDER BY year DESC,session",
                        (row["id"],),
                    )
                ]
                items.append(item)
            return dict(
                items=items,
                counts=counts,
                editions=editions,
                sessions=sessions,
                total=n,
                page=page,
                size=size,
            )

    @app.post("/v1/inbox/actions")
    def act(a: Action):
        ids = sorted(set(a.paper_ids))
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if a.action == "topic":
                if not a.topic:
                    raise HTTPException(422, "请先选择研究专题")
                reviews.topic(c, a.topic)
            for pid in ids:
                if not c.execute("SELECT 1 FROM papers WHERE id=?", (pid,)).fetchone():
                    raise HTTPException(404, "论文不存在")
                if a.action == "topic":
                    prior = c.execute(
                        "SELECT choice FROM radar_feedback WHERE topic=? AND paper_id=?",
                        (a.topic, pid),
                    ).fetchone()
                    if not prior or prior[0] != "keep":
                        reviews.decide(c, a.topic, pid, "keep", "", "论文收件箱")
                else:
                    label = (
                        "favorite" if a.action in ("star", "unstar") else "inbox_read"
                    )
                    if a.action in ("star", "read"):
                        c.execute(
                            "INSERT OR IGNORE INTO paper_marks(paper_id,label,created_at) VALUES(?,?,?)",
                            (pid, label, utc_now()),
                        )
                    else:
                        c.execute(
                            "DELETE FROM paper_marks WHERE paper_id=? AND label=?",
                            (pid, label),
                        )
        return {"count": len(ids)}

    @app.post("/v1/inbox/repair", status_code=202)
    def repair(r: Repair):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            c.create_function("pdf_ready", 2, valid_pdf)
            params = dict(
                source="inbox_pdf",
                venue="interspeech",
                year=r.year,
                session=r.session,
                download_pdf=True,
            )
            pending = c.execute(
                """SELECT id FROM jobs WHERE input_json=? AND status IN ('pending','running') ORDER BY id LIMIT 1""",
                (json.dumps(params, sort_keys=True, ensure_ascii=False),),
            ).fetchone()
            if pending:
                count = c.execute(
                    "SELECT count(*) FROM harvest_items WHERE job=?", (pending[0],)
                ).fetchone()[0]
                return {"job_id": pending[0], "count": count}
            rows = c.execute(
                """SELECT e.key,e.paper,e.pdf_url,p.title FROM inbox_conference e JOIN papers p ON p.id=e.paper
                WHERE e.year=? AND (?='' OR e.session=?) AND e.pdf_url IS NOT NULL AND """
                + READY
                + " IS NULL",
                (r.year, r.session, r.session),
            ).fetchall()
            if not rows:
                return {"job_id": None, "count": 0}
            jid = harvest.enqueue(c, params)
            c.executemany(
                """INSERT INTO harvest_items(job,key,paper_id,title,payload,pdf) VALUES(?,?,?,?,?,'pending')""",
                [
                    (
                        jid,
                        row["key"],
                        row["paper"],
                        row["title"],
                        json.dumps({"pdf_url": row["pdf_url"]}),
                    )
                    for row in rows
                ],
            )
            c.execute(
                "UPDATE harvest_runs SET enumerated=1,upstream_total=? WHERE id=?",
                (len(rows), jid),
            )
            return {"job_id": jid, "count": len(rows)}
