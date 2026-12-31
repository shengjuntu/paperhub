"""Immutable managed PDF bytes; source locations are provenance, never a read fallback."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
from tempfile import NamedTemporaryFile
from uuid import uuid4

from litreview_runtime.db import utc_now
from litreview_runtime.local_scan import infer_paper_from_path, sha256_file

from . import catalog, evidence, downloads
from .incremental import remember, revision


def relative(sha):
    return f"raw/pdf/{sha[:2]}/{sha[2:4]}/{sha}.pdf"


def publish(base, path, st, expected=None):
    """Copy from a stable file descriptor, verify bytes before publishing on the same volume."""
    tmp = base / "raw" / "staging"
    tmp.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    stage = None
    try:
        with path.open("rb") as src, NamedTemporaryFile(dir=tmp, delete=False) as dest:
            stage = Path(dest.name)
            # Handle and pathname IDs may have different widths on Windows volumes.
            opened = os.fstat(src.fileno())
            if (opened.st_size, opened.st_mtime_ns) != (st.st_size, st.st_mtime_ns) or (
                os.name != "nt" and revision(opened) != revision(st)
            ):
                raise ValueError("文件已改变，请重扫")
            head = src.read(1024)
            if b"%PDF-" not in head:
                raise ValueError("缺少 PDF 文件头，请检查原件")
            src.seek(0)
            while data := src.read(1024 * 1024):
                h.update(data)
                dest.write(data)
            dest.flush()
            os.fsync(dest.fileno())
            if revision(os.fstat(src.fileno())) != revision(opened):
                raise ValueError("文件写入中，请稍后重扫")
        sha = h.hexdigest()
        if expected and expected != sha:
            raise ValueError("原文件与登记的 SHA-256 不符，请按新版本重新扫描")
        if revision(path.stat()) != revision(st) or stage.stat().st_size != st.st_size:
            raise ValueError("原文件在复制时发生变化，请重扫")
        target = base / relative(sha)
        if target.is_file() and target.stat().st_size == st.st_size and sha256_file(target) == sha:
            return sha, target
        if sha256_file(stage) != sha:
            raise ValueError("托管副本校验失败")
        target.parent.mkdir(exist_ok=True, parents=True)
        os.replace(stage, target)
        return sha, target
    finally:
        if stage:
            stage.unlink(missing_ok=True)


def record(db, path, p, job=None, *, pid=None, remote=None, existing=None):
    """One catalog transaction per stable PDF. Never infer a download from mtime."""
    path = Path(path)
    base = db.path.resolve().parent
    st = path.stat()
    stamp = utc_now()
    device = p.get("device") or socket.gethostname()
    if remote:
        sid = None
        root = ""
        rel = remote["key"]
        original = remote["url"] or rel
        kind = p["source"]
        info = {**remote, "time_source": "paperhub"}
        display = relative(remote["sha"]) if remote.get("sha") else rel
    else:
        root = p["root"]
        if not path.resolve().is_relative_to(Path(root).resolve()) or path.is_symlink():
            raise ValueError("文件已移出来源目录或是链接")
        sid = p["source_id"]
        rel = path.relative_to(root).as_posix()
        original = str(path)
        display = original
        kind = "existing" if existing else "local"
        info = evidence.file_info(path, st)
        if existing:
            info["prior_registration"] = {
                k: existing[k] for k in ("path", "ctime", "mtime", "discovered_at", "sha256")
            }
    if not remote and not existing:
        with db.connect() as c:
            prev = c.execute(
                "SELECT * FROM vault_events WHERE source=? AND rel=? AND current=1 ORDER BY id DESC LIMIT 1",
                (sid, rel),
            ).fetchone()
        if prev and prev["root"] == root and prev["device"] == device:
            before = json.loads(prev["evidence"])
            previous = before.get("browser_downloads", [])
            records = p.get("_history", {}).get(os.path.normcase(str(path)), [])
            evidence.match(info, previous + records, prev["sha"], st.st_size)
            disk = base / relative(prev["sha"])
            comparable = {k: v for k, v in before.items() if k != "prior_registration"}
            if comparable == info and disk.is_file() and disk.stat().st_size == st.st_size:
                # Reading the source again catches equal-length replacements with restored timestamps.
                if (
                    sha256_file(path) == prev["sha"]
                    and revision(path.stat()) == revision(st)
                    and sha256_file(disk) == prev["sha"]
                ):
                    with db.connect() as c:
                        remember(c, prev["id"], p, path, st, disk)
                        if job:
                            c.execute(
                                "UPDATE harvest_items SET vault_file=? WHERE job=? AND key=?",
                                (prev["file_id"], job, original),
                            )
                    return prev["paper_id"], prev["file_id"], "unchanged"
            info = evidence.file_info(path, st)
    expected = remote["sha"] if remote else existing["sha256"] if existing else None
    sha, target = publish(base, path, st, expected)
    managed = relative(sha)
    with db.connect() as c:
        known = c.execute("SELECT 1 FROM vault_blobs WHERE sha=?", (sha,)).fetchone()
    meta = {} if known else evidence.pdf_info(target)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "INSERT OR IGNORE INTO vault_blobs VALUES(?,?,?,?,?)",
            (sha, managed, st.st_size, json.dumps(meta, ensure_ascii=False), stamp),
        )
        folder = None
        prior = None
        if sid:
            folder = catalog.ensure_dir(c, sid, rel.rpartition("/")[0])
            prior = c.execute(
                """SELECT * FROM vault_events WHERE source=? AND rel=? AND current=1 ORDER BY id DESC LIMIT 1""",
                (sid, rel),
            ).fetchone()
        old = c.execute(
            "SELECT * FROM paper_files WHERE path=? AND file_type='pdf' AND managed_rel IS NULL", (display,)
        ).fetchone()
        if existing:
            old = c.execute("SELECT * FROM paper_files WHERE id=?", (existing["id"],)).fetchone()
        if old and old["paper_id"]:
            pid = old["paper_id"]
            info.setdefault(
                "prior_registration",
                {k: old[k] for k in ("path", "ctime", "mtime", "discovered_at", "sha256")},
            )
        if not remote:
            previous = []
            if prior and prior["sha"] == sha and prior["original"] == original and prior["device"] == device:
                details = json.loads(prior["evidence"])
                previous = details.get("browser_downloads", [])
                if "prior_registration" in details:
                    info.setdefault("prior_registration", details["prior_registration"])
            records = p.get("_history", {}).get(os.path.normcase(str(path)), [])
            evidence.match(info, previous + records, sha, st.st_size)
        fingerprint = hashlib.sha256(
            json.dumps([sha, original, device, info], sort_keys=True).encode()
        ).hexdigest()
        if prior and prior["stamp"] == fingerprint and not old:
            fid = prior["file_id"]
            remember(c, prior["id"], p, path, st, target)
            if job:
                c.execute("UPDATE harvest_items SET vault_file=? WHERE job=? AND key=?", (fid, job, original))
            return prior["paper_id"], fid, "unchanged"
        if prior:
            c.execute("UPDATE vault_events SET current=0 WHERE source=? AND rel=?", (sid, rel))
        reuse = None
        created = False
        if not pid:
            same = c.execute(
                "SELECT id,paper_id FROM paper_files WHERE managed_rel=? AND paper_id IS NOT NULL ORDER BY id LIMIT 1",
                (managed,),
            ).fetchone()
            if same:
                pid = same["paper_id"]
            elif (
                prior
                and not c.execute(
                    "SELECT 1 FROM vault_events WHERE file_id=? AND current=1", (prior["file_id"],)
                ).fetchone()
            ):
                pid = prior["paper_id"]
                reuse = prior["file_id"]
            else:
                paper = infer_paper_from_path(path)
                if paper.source == "local":
                    paper.source_id = "managed:" + sha
                pid, created = db.write_paper(c, paper, local_hint=True)
        current = c.execute(
            "SELECT id FROM paper_files WHERE managed_rel=? AND paper_id=? LIMIT 1", (managed, pid)
        ).fetchone()
        modified = info.get("original_modified_at") or info.get("downloaded_at")
        birth = info.get("original_created_at")
        if old or reuse:
            fid = old["id"] if old else reuse
            c.execute(
                """UPDATE paper_files SET paper_id=?,managed_rel=?,sha256=?,size_bytes=?,ctime=?,mtime=?,
                parse_status=CASE WHEN sha256=? THEN parse_status ELSE 'pending' END,error_msg=NULL WHERE id=?""",
                (pid, managed, sha, st.st_size, birth, modified, sha, fid),
            )
        elif current:
            fid = current[0]
        else:
            if c.execute("SELECT 1 FROM paper_files WHERE path=?", (display,)).fetchone():
                display = f"managed/{pid}/{sha}.pdf"
            fid = c.execute(
                """INSERT INTO paper_files(paper_id,path,sha256,size_bytes,file_type,ctime,mtime,
                         discovered_at,parse_status,managed_rel) VALUES(?,?,?,?,'pdf',?,?,?,'pending',?)""",
                (pid, display, sha, st.st_size, birth, modified, stamp, managed),
            ).lastrowid
        uid = uuid4().hex
        event = c.execute(
            """INSERT INTO vault_events(uid,source,folder,rel,sha,paper_id,file_id,job,
                 kind,original,device,root,captured,downloaded,candidate,evidence,stamp)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                uid,
                sid,
                folder,
                rel,
                sha,
                pid,
                fid,
                job,
                kind,
                original,
                device,
                root,
                stamp,
                info.get("downloaded_at"),
                info.get("estimated_downloaded_at"),
                json.dumps(info, ensure_ascii=False),
                fingerprint,
            ),
        ).lastrowid
        downloads.capture(c, uid, original, sha, st.st_size, info)
        if not remote:
            remember(c, event, p, path, st, target)
        if remote:
            c.execute(
                "UPDATE harvest_refs SET file_id=?,file_version=? WHERE origin=? AND key=?",
                (fid, remote["version"], remote["owner"], remote["key"]),
            )
        else:
            c.execute(
                """INSERT INTO harvest_refs(origin,key,paper_id,file_id,fingerprint) VALUES('local',?,?,?,?)
                    ON CONFLICT(origin,key) DO UPDATE SET paper_id=excluded.paper_id,file_id=excluded.file_id,
                    fingerprint=excluded.fingerprint""",
                (original, pid, fid, fingerprint),
            )
        if job:
            c.execute(
                "UPDATE harvest_items SET vault_file=? WHERE job=? AND key=?",
                (fid, job, remote["key"] if remote else original),
            )
        return pid, fid, ("inserted" if created else "updated")


def adopt(db, job, row):
    with db.connect() as c:
        f = c.execute("SELECT * FROM paper_files WHERE id=?", (int(row["key"]),)).fetchone()
        if not f:
            raise ValueError("找不到原文件记录")
        if f["managed_rel"]:
            return f["paper_id"], "unchanged", "local"
        path = Path(f["path"])
        if not path.is_absolute() or not path.is_file():
            raise ValueError("原件不可访问，请在迁移前连接原目录")
        roots = [Path(r[0]) for r in c.execute("SELECT root FROM vault_sources")]
        roots.extend(
            Path(r[0])
            for r in c.execute(
                """SELECT DISTINCT json_extract(j.input_json,'$.root')
                FROM harvest_items i JOIN jobs j ON j.id=i.job WHERE i.key=? AND j.kind='collect_local'
                AND json_extract(j.input_json,'$.root') IS NOT NULL""",
                (str(path),),
            )
        )
        root = max(
            (r for r in roots if path.is_relative_to(r)), key=lambda r: len(r.parts), default=path.parent
        )
        legacy = db.path.resolve().parent / "downloads"
        if path.is_relative_to(legacy):
            root = legacy
        sid = catalog.save(c, str(root), auto=True)
        if root == legacy:
            c.execute("UPDATE vault_sources SET enabled=0,name='已归档的历史下载' WHERE id=?", (sid,))
        c.execute("INSERT OR IGNORE INTO vault_runs VALUES(?,?)", (job, sid))
    pid, fid, action = record(db, path, dict(source_id=sid, root=str(root)), job, existing=f)
    return pid, action, "local"


def snapshot(c, src, dst):
    """A workspace copy must not point back to the source vault."""
    for (sha,) in c.execute("SELECT sha FROM vault_blobs"):
        rel = relative(sha)
        dest = dst / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            with (src / rel).open("rb") as reader, dest.open("xb") as out:
                shutil.copyfileobj(reader, out)
        if sha256_file(dest) != sha:
            raise ValueError("托管副本快照校验失败")
    c.execute("UPDATE vault_sources SET enabled=0")
    c.commit()
    if (
        c.execute("SELECT 1 FROM vault_sources LIMIT 1").fetchone()
        or c.execute("SELECT 1 FROM vault_blobs LIMIT 1").fetchone()
    ):
        root = dst / "raw" / "acquisitions"
        root.mkdir(parents=True, exist_ok=True)
        with (root / "snapshot.jsonl").open("x", encoding="utf8") as f:
            catalog.export_records(c, f)
