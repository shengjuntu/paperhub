"""Durable conference editions and worker checkpoints. No network I/O in UI controls."""

import hashlib
import json
import re
import time
from typing import Literal

from confgrab.downloader import DownloadStopped
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .pdf import valid_pdf

BUILTINS = {
    "interspeech": ("Interspeech", "isca"),
    "iclr": ("ICLR", "openreview"),
    "neurips": ("NeurIPS", "openreview"),
    "acl": ("ACL", "acl"),
    "emnlp": ("EMNLP", "acl"),
    "naacl": ("NAACL", "acl"),
}


class Venue(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    platform: Literal["openreview", "acl"]
    code: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def check(self):
        if self.platform == "acl":
            if not re.fullmatch("[a-zA-Z0-9]+", self.code):
                raise ValueError("请填写 ACL Anthology 会议缩写，例如 eacl")
            self.code = self.code.lower()
        else:
            if not re.fullmatch(
                r"[a-zA-Z0-9_.-]+(?:/(?:[a-zA-Z0-9_.-]+|\{year\}))+", self.code
            ) or any(x in (".", "..") for x in self.code.split("/")):
                raise ValueError(
                    "请填写 OpenReview Venue ID，例如 ICLR.cc/{year}/Conference"
                )
            self.code = re.sub(r"(?<=/)(?:19|20)\d{2}(?=/|$)", "{year}", self.code)
        return self

    @property
    def slug(self):
        return (
            "custom-"
            + hashlib.sha256((self.platform + ":" + self.code).encode()).hexdigest()[
                :20
            ]
        )


def init(db, c):
    c.execute(
        "CREATE INDEX IF NOT EXISTS conference_doi ON papers(doi COLLATE NOCASE) WHERE doi IS NOT NULL"
    )
    c.execute("""CREATE TABLE IF NOT EXISTS conference_sources(
        slug TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, platform TEXT NOT NULL,
        code TEXT NOT NULL, UNIQUE(platform,code))""")
    for col, typ in (
        ("pause_requested", "INTEGER DEFAULT 0"),
        ("live", "TEXT"),
        ("check_scope", "TEXT"),
        ("filled", "INTEGER DEFAULT 0"),
    ):
        db._ensure_column(c, "harvest_runs", col, typ)
    if not any(
        row[1] == "conf_session"
        for row in c.execute("PRAGMA table_info(harvest_items)")
    ):
        db._ensure_column(c, "harvest_items", "conf_session", "TEXT")
        db._ensure_column(c, "harvest_items", "has_link", "INTEGER")
        c.execute("""UPDATE harvest_items AS i SET vault_file=(
            SELECT file_id FROM harvest_refs r JOIN jobs j ON j.id=i.job
            WHERE r.origin='confgrab:'||json_extract(j.input_json,'$.venue') AND r.key=i.key
            AND r.paper_id=i.paper_id AND r.snapshot_job=i.job)
            WHERE i.pdf='ready' AND i.vault_file IS NULL AND i.job IN (SELECT id FROM jobs WHERE kind='collect_conference')""")
        c.execute("""UPDATE harvest_items SET conf_session=coalesce(json_extract(payload,'$.extra.session'),''),
            has_link=coalesce(json_extract(payload,'$.pdf_url'),'')<>''
            WHERE job IN (SELECT id FROM jobs WHERE kind='collect_conference')""")
    c.execute(
        "CREATE INDEX IF NOT EXISTS conference_session ON harvest_items(job,conf_session) WHERE conf_session IS NOT NULL"
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS conference_download ON vault_events(job,file_id,rel) WHERE job IS NOT NULL"
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS conference_jobs ON jobs(id) WHERE kind='collect_conference'"
    )


def venues(c):
    return [
        {"slug": k, "name": v[0], "platform": v[1]} for k, v in BUILTINS.items()
    ] + [dict(r) for r in c.execute("SELECT * FROM conference_sources ORDER BY name")]


def resolve(c, p):
    if p["venue"] in BUILTINS or p.get("platform") == "list":
        return p
    row = c.execute(
        "SELECT * FROM conference_sources WHERE slug=?", (p["venue"],)
    ).fetchone()
    if not row:
        raise ValueError("请先添加会议来源")
    return {**p, "name": row["name"], "platform": row["platform"], "code": row["code"]}


def edition(c, p, active=False):
    return c.execute(
        """SELECT id,status FROM jobs WHERE kind='collect_conference'
        AND json_extract(input_json,'$.venue')=? AND json_extract(input_json,'$.year')=?
        AND coalesce(json_extract(input_json,'$.accepted_only'),0)=?
        AND (?=0 OR status IN ('pending','running','paused'))
        ORDER BY id DESC LIMIT 1""",
        (p["venue"], p["year"], p.get("accepted_only", False), active),
    ).fetchone()


def import_list(db, name, year, items, download_pdf, digest):
    """A new list for this edition adds/revises entries, retaining omitted papers."""
    from .store import enqueue

    slug = "list-" + hashlib.sha256(name.casefold().encode()).hexdigest()[:20]
    p = {
        "source": "conference",
        "platform": "list",
        "venue": slug,
        "name": name,
        "year": year,
        "accepted_only": False,
        "download_pdf": download_pdf,
        "digest": digest,
    }
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        last = edition(c, p)
        if last and last["status"] in ("pending", "running", "paused"):
            raise ValueError("此会议清单仍在处理中，请完成后再追加")
        jid = enqueue(c, p)
        if last:
            for row in c.execute(
                "SELECT key,payload FROM harvest_items WHERE job=?", (last["id"],)
            ):
                prior = json.loads(row["payload"])
                key = row["key"]
                if key not in items:
                    items[key] = prior
                else:
                    updated = items[key]
                    if (
                        prior.get("doi")
                        and updated["doi"]
                        and prior["doi"] != updated["doi"]
                    ):
                        raise ValueError("同一编号的 DOI 发生变化，请先核对清单")
                    for field in (
                        "doi",
                        "authors",
                        "abstract",
                        "html_url",
                        "pdf_url",
                        "extra",
                    ):
                        if not updated[field] or (
                            field == "extra" and not updated[field]["session"]
                        ):
                            updated[field] = prior[field]
        c.executemany(
            """INSERT INTO harvest_items(job,key,title,payload,pdf,conf_session,has_link)
                 VALUES(?,?,?,?,?,?,?)""",
            (
                (
                    jid,
                    k,
                    r["title"],
                    json.dumps(
                        {**r, "venue": slug, "booktitle": name}, ensure_ascii=False
                    ),
                    "pending" if download_pdf else "not_requested",
                    r["extra"]["session"],
                    bool(r["pdf_url"]),
                )
                for k, r in items.items()
            ),
        )
        c.execute(
            "UPDATE harvest_runs SET enumerated=1,upstream_total=? WHERE id=?",
            (len(items), jid),
        )
        return {"job_id": jid, "size": len(items)}


class Paused(DownloadStopped):
    pass


def checkpoint(db, jid, live=None):
    with db.connect() as c:
        if live is not None:
            c.execute(
                "UPDATE harvest_runs SET live=? WHERE id=?",
                (json.dumps(live, ensure_ascii=False), jid),
            )
        if c.execute(
            "SELECT pause_requested FROM harvest_runs WHERE id=?", (jid,)
        ).fetchone()[0]:
            raise Paused()


def transfer(db, jid, key, title):
    start = time.monotonic()
    last = 0
    initial = None

    def report(received, expected):
        nonlocal start, last, initial
        now = time.monotonic()
        if initial is None or received < initial:
            initial = received
            start = now
        elif now - last < 0.4 or received == expected:
            return
        last = now
        speed = int((received - initial) / max(0.001, now - start))
        checkpoint(
            db,
            jid,
            {
                "phase": "download",
                "key": key,
                "title": title,
                "received": received,
                "expected": expected,
                "speed": speed,
            },
        )

    return report


def control(db, jid, command, session=""):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            """SELECT j.status,j.input_json,h.pause_requested,h.enumerated FROM jobs j JOIN
            harvest_runs h ON h.id=j.id WHERE j.id=? AND j.kind='collect_conference'""",
            (jid,),
        ).fetchone()
        if not row:
            raise ValueError("找不到会议采集任务")
        status = row["status"]
        if command == "pause" and status in ("pending", "running"):
            if status == "pending":
                c.execute("UPDATE jobs SET status='paused' WHERE id=?", (jid,))
            else:
                c.execute(
                    "UPDATE harvest_runs SET pause_requested=1 WHERE id=?", (jid,)
                )
        elif command == "resume" and status == "paused":
            c.execute("UPDATE harvest_runs SET pause_requested=0 WHERE id=?", (jid,))
            c.execute("UPDATE jobs SET status='pending' WHERE id=?", (jid,))
        elif (
            command == "repair"
            and status in ("failed", "partial", "success")
            and row["enumerated"]
        ):
            p = json.loads(row["input_json"])
            if edition(c, p, active=True):
                raise ValueError("同一会议已有任务，请先完成该任务")
            if (
                session
                and not c.execute(
                    "SELECT 1 FROM harvest_items WHERE job=? AND conf_session=?",
                    (jid, session),
                ).fetchone()
            ):
                raise ValueError("此届会议没有这个分会场")
            c.execute(
                "UPDATE harvest_runs SET check_scope=?,attempt=attempt+1,filled=1,pause_requested=0,live=NULL WHERE id=?",
                (session, jid),
            )
            c.execute(
                "UPDATE jobs SET status='pending',error_msg=NULL,finished_at=NULL,result_json=NULL,progress=0 WHERE id=?",
                (jid,),
            )
        else:
            raise ValueError("任务状态已变化，请刷新后重试")


def check_files(db, jid, p, session):
    """Verify only the requested scope off the web thread. Queue missing files, not good ones."""
    from .ingest import fingerprint, origin

    with db.connect() as c:
        rows = c.execute(
            """SELECT i.key,i.pdf,i.state,i.paper_id,i.vault_file,i.has_link,i.action,
            r.file_id,r.file_version,r.snapshot_job,f.size_bytes,disk_path(f.path,f.managed_rel) path,
            json_extract(i.payload,'$.pdf_url') url, json_extract(i.payload,'$.arxiv_id') arxiv
            FROM harvest_items i LEFT JOIN harvest_refs r ON r.origin=? AND i.key=r.key
            LEFT JOIN paper_files f ON f.id=r.file_id WHERE i.job=? AND (?='' OR i.conf_session=?)""",
            (origin(p), jid, session, session),
        ).fetchall()
    updates = []
    for pos, r in enumerate(rows):
        if pos % 100 == 0:
            checkpoint(db, jid, {"phase": "check", "checked": pos, "total": len(rows)})
        if r["action"] == "out_of_scope":
            continue
        ready = False
        if r["file_id"] and r["paper_id"]:
            from .ingest import ARXIV

            match = ARXIV.fullmatch(str(r["arxiv"] or ""))
            version = fingerprint([r["url"], (match[2] or "") if match else ""])
            ready = (
                (r["snapshot_job"] or 0) > jid or r["file_version"] == version
            ) and valid_pdf(r["path"], r["size_bytes"])
        if ready:
            updates.append(("done", "ready", r["file_id"], jid, r["key"]))
        elif not r["has_link"] and r["paper_id"] and r["snapshot_job"] == jid:
            updates.append(("done", "no_url", None, jid, r["key"]))
        else:
            updates.append(("pending", "pending", None, jid, r["key"]))
    with db.connect() as c:
        c.executemany(
            "UPDATE harvest_items SET state=?,pdf=?,vault_file=?,error=NULL WHERE job=? AND key=?",
            updates,
        )
        c.execute(
            "UPDATE harvest_runs SET check_scope=NULL,live=NULL WHERE id=?", (jid,)
        )


def editions(c):
    # Keep the last complete catalogue available if a later discovery fails.
    rows = c.execute("""WITH runs AS (
        SELECT j.id,j.status,j.input_json,j.created_at,h.enumerated,h.pause_requested,
          json_extract(j.result_json,'$.found') found,json_extract(j.result_json,'$.ready') ready,
          max(j.id) OVER scope newest,
          max(CASE WHEN h.enumerated THEN j.id END) OVER scope complete
        FROM jobs j JOIN harvest_runs h ON j.id=h.id WHERE kind='collect_conference'
        WINDOW scope AS (PARTITION BY json_extract(input_json,'$.venue'),json_extract(input_json,'$.year'),
            coalesce(json_extract(input_json,'$.accepted_only'),0)))
        SELECT * FROM runs WHERE id=newest OR id=complete OR status IN ('running','paused','pending') ORDER BY
        CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 WHEN 'paused' THEN 2 ELSE 3 END,id DESC""")
    result = []
    for r in rows:
        d = dict(r)
        d["params"] = json.loads(d.pop("input_json"))
        result.append(d)
    return result


def report(c, jid, session, mode, offset, limit):
    run = c.execute(
        """SELECT j.id,j.status,j.created_at,j.finished_at,j.error_msg,j.input_json,
        h.pause_requested,h.enumerated,h.upstream_total,h.live,h.attempt,h.check_scope,h.filled
        FROM jobs j JOIN harvest_runs h ON j.id=h.id WHERE j.id=? AND j.kind='collect_conference'""",
        (jid,),
    ).fetchone()
    if not run:
        raise ValueError("找不到会议采集任务")
    d = dict(run)
    d["params"] = json.loads(d.pop("input_json"))
    d["live"] = json.loads(d["live"] or "{}") if d["status"] == "running" else {}
    d["sessions"] = [
        dict(x)
        for x in c.execute(
            """SELECT conf_session name,count(*) total FROM harvest_items
        WHERE job=? AND conf_session<>'' GROUP BY conf_session ORDER BY conf_session""",
            (jid,),
        )
    ]
    base = """ FROM harvest_items i WHERE i.job=? AND (?='' OR i.conf_session=?) AND i.action IS NOT 'out_of_scope'"""
    args = (jid, session, session)
    counts = c.execute(
        """SELECT count(*) found,count(i.paper_id) metadata,count(*) FILTER(WHERE i.state='failed') failed,
        count(*) FILTER(WHERE i.state='pending') pending,
        count(*) FILTER(WHERE i.state='failed' AND i.paper_id IS NULL) metadata_failed,
        count(*) FILTER(WHERE i.state='failed' AND i.paper_id IS NOT NULL) download_failed,
        count(*) FILTER(WHERE i.pdf='ready') ready,
        count(*) FILTER(WHERE i.paper_id IS NOT NULL AND NOT i.has_link AND i.pdf<>'ready') no_url,
        count(*) FILTER(WHERE i.pdf='ready' AND i.vault_file IS NOT NULL
            AND EXISTS(SELECT 1 FROM vault_events e WHERE e.job=i.job AND e.file_id=i.vault_file AND e.rel=i.key)) downloaded,
        count(*) FILTER(WHERE i.pdf='ready' AND f.parse_status='success' AND
             (SELECT r.text_chars FROM paper_parse_runs r WHERE r.file_id=f.id AND r.status='success'
              ORDER BY r.id DESC LIMIT 1)>0) readable,
        count(*) FILTER(WHERE i.pdf='ready' AND f.parse_status='failed') parse_failed
        FROM harvest_items i LEFT JOIN paper_files f ON f.id=i.vault_file
        WHERE i.job=? AND (?='' OR i.conf_session=?) AND i.action IS NOT 'out_of_scope'""",
        args,
    ).fetchone()
    d.update(dict(counts))
    d["reused"] = d["ready"] - d["downloaded"]
    d["missing"] = d["found"] - d["ready"]
    d["total"] = d["found" if mode == "all" else mode]
    cond = {
        "all": "",
        "failed": " AND i.state='failed'",
        "missing": " AND i.pdf<>'ready'",
        "ready": " AND i.pdf='ready'",
        "no_url": " AND i.paper_id IS NOT NULL AND NOT i.has_link AND i.pdf<>'ready'",
        "pending": " AND i.state='pending'",
    }[mode]
    d["items"] = [
        dict(r)
        for r in c.execute(
            """SELECT i.key,i.title,i.paper_id,i.state,i.pdf,i.error,i.conf_session,
        i.has_link,(SELECT parse_status FROM paper_files WHERE id=i.vault_file) parse_status,
        (SELECT r.text_chars>0 FROM paper_parse_runs r WHERE r.file_id=i.vault_file AND r.status='success'
              ORDER BY r.id DESC LIMIT 1) readable,
        EXISTS(SELECT 1 FROM vault_events e WHERE e.job=i.job AND e.file_id=i.vault_file AND e.rel=i.key) downloaded"""
            + base
            + cond
            + " ORDER BY i.key LIMIT ? OFFSET ?",
            (*args, limit, offset),
        )
    ]
    return d
