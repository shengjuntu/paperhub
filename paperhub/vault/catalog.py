"""Durable source identities and an append-only record of original PDF locations."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import socket
import time
from uuid import uuid4

from litreview_runtime.db import utc_now


def init(db):
    with db.connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS vault_sources(
          id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, name TEXT NOT NULL, device TEXT NOT NULL,
          root TEXT NOT NULL, root_key TEXT NOT NULL UNIQUE, recursive INTEGER NOT NULL, auto_index INTEGER NOT NULL,
          minutes INTEGER NOT NULL DEFAULT 0, next_due INTEGER NOT NULL DEFAULT 0,
          enabled INTEGER NOT NULL DEFAULT 1, history TEXT NOT NULL DEFAULT '', created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS vault_dirs(
          id INTEGER PRIMARY KEY, source INTEGER NOT NULL REFERENCES vault_sources,
          rel TEXT NOT NULL, parent TEXT, name TEXT NOT NULL, UNIQUE(source,rel));
        CREATE INDEX IF NOT EXISTS vault_parent ON vault_dirs(source,parent,name);
        CREATE TABLE IF NOT EXISTS vault_blobs(
          sha TEXT PRIMARY KEY, rel TEXT NOT NULL UNIQUE, size INTEGER NOT NULL, meta TEXT NOT NULL, created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS vault_events(
          id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, source INTEGER REFERENCES vault_sources,
          folder INTEGER REFERENCES vault_dirs, rel TEXT NOT NULL, sha TEXT NOT NULL REFERENCES vault_blobs,
          paper_id INTEGER NOT NULL, file_id INTEGER NOT NULL, job INTEGER,
          kind TEXT NOT NULL, original TEXT NOT NULL, device TEXT NOT NULL, root TEXT NOT NULL,
          captured TEXT NOT NULL, downloaded TEXT, candidate TEXT, evidence TEXT NOT NULL,
          stamp TEXT NOT NULL, current INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS vault_checks(
          event INTEGER PRIMARY KEY REFERENCES vault_events(id) ON DELETE CASCADE,
          original TEXT NOT NULL, managed TEXT NOT NULL, history TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS vault_file ON vault_events(file_id,current);
        CREATE INDEX IF NOT EXISTS vault_sha ON vault_events(sha);
        CREATE INDEX IF NOT EXISTS vault_paper ON vault_events(paper_id);
        CREATE INDEX IF NOT EXISTS vault_path ON vault_events(source,rel,current);
        CREATE INDEX IF NOT EXISTS vault_folder ON vault_events(folder,current,rel);
        CREATE INDEX IF NOT EXISTS vault_batch ON vault_events(job);
        CREATE TABLE IF NOT EXISTS vault_runs(job INTEGER PRIMARY KEY, source INTEGER REFERENCES vault_sources);
        CREATE INDEX IF NOT EXISTS vault_run_source ON vault_runs(source,job);
        """)
        db._ensure_column(c, "vault_sources", "excluded", "TEXT NOT NULL DEFAULT '[]'")
        db._ensure_column(c, "harvest_items", "vault_file", "INTEGER")
        db._ensure_column(c, "harvest_runs", "skipped_pdf", "INTEGER NOT NULL DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS harvest_vault_file ON harvest_items(job,vault_file)")

    from . import downloads

    downloads.init(db)


def validate_root(db, raw):
    if not str(raw).strip():
        raise ValueError("请填写目录的绝对路径")
    path = Path(str(raw).strip().strip('"')).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("找不到目录，请使用运行 PaperHub 的电脑上的绝对路径")
    path = path.resolve()
    data = db.path.resolve().parent
    if path == data or data.is_relative_to(path):
        raise ValueError("请选取论文子目录，扫描范围不能包含工作区数据库")
    if any(
        path.is_relative_to(data / d)
        for d in ("raw", "artifacts", "downloads", db.path.name + ".review-files")
    ):
        raise ValueError("不能将托管库、下载缓存或解析产物作为来源")
    return str(path)


def save(
    c,
    root,
    name=None,
    device=None,
    recursive=True,
    auto_index=True,
    minutes=0,
    history="",
    sid=None,
    auto=False,
    excluded=None,
):
    key = os.path.normcase(root)
    prior = c.execute("SELECT id FROM vault_sources WHERE root_key=?", (key,)).fetchone()
    if prior and auto:
        return prior[0]
    if prior and prior[0] != sid:
        raise ValueError("此目录已登记，请编辑已有来源")
    name = (name or "").strip() or Path(root).name or root
    device = (device or "").strip() or socket.gethostname()
    args = (
        name,
        device,
        root,
        key,
        int(recursive),
        int(auto_index),
        minutes,
        int(time.time()) + minutes * 60,
        history,
    )
    if sid is None:
        sid = c.execute(
            """INSERT INTO vault_sources(name,device,root,root_key,recursive,auto_index,minutes,
                      next_due,history,uid,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (*args, uuid4().hex, utc_now()),
        ).lastrowid
    elif not c.execute(
        """UPDATE vault_sources SET name=?,device=?,root=?,root_key=?,recursive=?,
                   auto_index=?,minutes=?,next_due=?,history=? WHERE id=?""",
        (*args, sid),
    ).rowcount:
        raise ValueError("来源不存在")
    clean = []
    for item in excluded or []:
        d = PurePosixPath(item.strip().replace(chr(92), "/"))
        if d.is_absolute() or ".." in d.parts or not d.parts or ":" in d.parts[0]:
            raise ValueError("排除项应为来源内的相对子目录，例如 temp 或 ASR/old")
        if d.as_posix() not in clean:
            clean.append(d.as_posix())
    c.execute("UPDATE vault_sources SET excluded=? WHERE id=?", (json.dumps(clean, ensure_ascii=False), sid))
    ensure_dir(c, sid, "")
    return sid


def ensure_dir(c, sid, rel):
    current = ""
    for part in ("", *PurePosixPath(rel).parts):
        parent = current if part else None
        current = (current + "/" if current else "") + part
        c.execute(
            "INSERT OR IGNORE INTO vault_dirs(source,rel,parent,name) VALUES(?,?,?,?)",
            (sid, current, parent, part),
        )
    return c.execute("SELECT id FROM vault_dirs WHERE source=? AND rel=?", (sid, rel)).fetchone()[0]


def params(s):
    return dict(
        source="local",
        source_id=s["id"],
        root=s["root"],
        recursive=bool(s["recursive"]),
        prepare_index=bool(s["auto_index"]),
        hash_files=True,
        device=s["device"],
        history=s["history"],
        excluded=json.loads(s["excluded"]),
        pdf_only=True,
    )


def register(c, p):
    if p["source"] != "local":
        return p
    p = dict(p)
    if not p.get("source_id"):
        p["source_id"] = save(
            c, p["root"], recursive=p["recursive"], auto_index=p.get("prepare_index", False), auto=True
        )
    p.setdefault(
        "device", c.execute("SELECT device FROM vault_sources WHERE id=?", (p["source_id"],)).fetchone()[0]
    )
    return p


def tick(c, now, enqueue):
    for s in c.execute(
        "SELECT * FROM vault_sources WHERE enabled AND minutes>0 AND next_due<=?", (now,)
    ).fetchall():
        enqueue(c, params(s))
        c.execute("UPDATE vault_sources SET next_due=? WHERE id=?", (now + s["minutes"] * 60, s["id"]))


def export_records(c, stream, job=None):
    """Self-describing source, directory and acquisition rows. No browser database is exported."""
    for r in c.execute(
        """SELECT uid,name,device,root,recursive,created FROM vault_sources
                        WHERE ? IS NULL OR id IN (SELECT source FROM vault_events WHERE job=?)""",
        (job, job),
    ):
        stream.write(json.dumps(dict(type="source", **dict(r)), ensure_ascii=False) + "\n")
    for r in c.execute(
        """SELECT s.uid source_uid,d.rel FROM vault_dirs d JOIN vault_sources s ON s.id=d.source
                         WHERE ? IS NULL OR d.source IN (SELECT source FROM vault_events WHERE job=?)""",
        (job, job),
    ):
        stream.write(json.dumps(dict(type="directory", **dict(r)), ensure_ascii=False) + "\n")
    sql = """SELECT e.*,s.uid source_uid,b.rel storage_path,b.size,b.meta FROM vault_events e
        JOIN vault_blobs b ON b.sha=e.sha LEFT JOIN vault_sources s ON s.id=e.source"""
    if job is not None:
        sql += " WHERE e.job=?"
    for r in c.execute(sql + " ORDER BY e.id", () if job is None else (job,)):
        row = dict(r)
        for key in ("meta", "evidence"):
            row[key] = json.loads(row[key])
        stream.write(json.dumps(dict(type="acquisition", **row), ensure_ascii=False) + "\n")


def manifest(db, job):
    with db.connect() as c:
        c.execute("BEGIN")
        if not c.execute("SELECT 1 FROM vault_events WHERE job=? LIMIT 1", (job,)).fetchone():
            return
        folder = db.path.resolve().parent / "raw" / "acquisitions"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{db.path.name}-{job}.jsonl"
        tmp = folder / (uuid4().hex + ".tmp")
        try:
            with tmp.open("x", encoding="utf8") as f:
                export_records(c, f, job)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
