"""One OS-locked acquisition worker per workspace. The Web process owns its lifetime."""

import argparse
import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from litreview_runtime.db import LitReviewDB, utc_now

from . import conferences, ingest, sources, store
from paperhub.vault import catalog, evidence, incremental


@contextmanager
def workspace_lock(path):
    with open(str(path) + ".harvest.lock", "a+b") as f:
        if os.name == "nt":
            import msvcrt

            if not f.tell():
                f.write(b"0")
                f.flush()
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
        else:
            import fcntl

            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True


def recover(db):
    with db.connect() as c:
        c.execute("""UPDATE jobs SET status='paused' WHERE status='running' AND
            id IN (SELECT id FROM harvest_runs WHERE pause_requested=1)""")
        c.execute("""UPDATE jobs SET status='pending' WHERE status='running'
                     AND id IN (SELECT id FROM harvest_runs)""")


def stage(db, jid, p):
    info = {}
    previous = None
    if p["source"] == "zotero":
        with db.connect() as c:
            row = c.execute(
                "SELECT version FROM zotero_collections WHERE scope=?",
                (sources.collection_scope(p),),
            ).fetchone()
            previous = row[0] if row else None
    conference = p["source"] == "conference"
    if conference:
        conferences.checkpoint(db, jid, {"phase": "discover"})
        if p["venue"] in ("acl", "naacl", "emnlp") or p.get("platform") == "acl":
            with db.connect() as c:
                info["staged"] = {
                    r[0]: json.loads(r[1])
                    for r in c.execute(
                        "SELECT key,payload FROM harvest_items WHERE job=? AND json_extract(payload,'$.status') IS NOT 'failed'",
                        (jid,),
                    )
                }
    # Discovery is replayable. Only a complete enumeration may replace collection membership.
    with db.connect() as c:
        c.execute("DELETE FROM harvest_items WHERE job=?", (jid,))
    pending = []
    skipped = 0
    cached = []
    scan = incremental.Scan(db, p) if p["source"] == "local" else None

    last_check = 0

    def flush():
        if pending:
            with db.connect() as c:
                c.executemany(
                    """INSERT INTO harvest_items(job,key,title,payload,pdf,conf_session,has_link) VALUES(?,?,?,?,?,?,?)
                      ON CONFLICT(job,key) DO UPDATE SET title=excluded.title,payload=excluded.payload,conf_session=excluded.conf_session,has_link=excluded.has_link""",
                    pending,
                )
            pending.clear()

    if p["source"] == "adopt":
        with db.connect() as c:
            c.execute(
                """INSERT INTO harvest_items(job,key,title,payload) SELECT ?,CAST(id AS TEXT),path,'{}'
                  FROM paper_files WHERE file_type='pdf' AND managed_rel IS NULL""",
                (jid,),
            )
            c.execute("UPDATE harvest_runs SET enumerated=1 WHERE id=?", (jid,))
        return
    try:
        for key, title, raw in sources.discover(p, info, previous):
            if scan is not None and key.lower().endswith(".pdf"):
                hit = scan.hit(Path(key))
                if hit is not None:
                    # A later scan can request parsing for a prior metadata-only import.
                    # Only those pending IDs need to be visible to the index builder.
                    if p.get("prepare_index") and hit["parse_status"] in (
                        None,
                        "pending",
                    ):
                        cached.append(
                            (jid, key, title, hit["paper_id"], hit["file_id"])
                        )
                    else:
                        skipped += 1
                    continue
            pending.append(
                (
                    jid,
                    key,
                    title,
                    json.dumps(raw, ensure_ascii=False),
                    "pending" if p.get("download_pdf") else "not_requested",
                    (raw.get("extra") or {}).get("session", "") if conference else None,
                    bool(raw.get("pdf_url")) if conference else None,
                )
            )
            if conference and time.monotonic() - last_check >= 0.45:
                flush()
                conferences.checkpoint(db, jid, {"phase": "discover", "title": title})
                last_check = time.monotonic()
            elif len(pending) >= (500 if scan is not None else 25):
                flush()
    finally:
        flush()
    with db.connect() as c:
        if scan is not None:
            scan.finish(c)
            c.execute(
                "UPDATE harvest_runs SET skipped_pdf=? WHERE id=?", (skipped, jid)
            )
            if cached:
                c.executemany(
                    """INSERT INTO harvest_items(job,key,title,paper_id,vault_file,payload,state,pdf,action)
                       VALUES(?,?,?,?,?,'{}','done','local','cached')""",
                    cached,
                )
        if p.get("source_id"):
            for directory in info.get("directories", ()):
                catalog.ensure_dir(c, p["source_id"], directory)
        count = c.execute(
            "SELECT count(*) FROM harvest_items WHERE job=?", (jid,)
        ).fetchone()[0]
        if p["source"] == "arxiv" and count != info["total"]:
            raise ValueError("arXiv 去重条数与来源总数不一致，请重试或缩小日期范围")
        if conference and count == 0:
            raise ValueError("此届会议未发现条目，请核对年份、来源可用性和录用筛选")
        c.execute(
            "UPDATE harvest_runs SET enumerated=1,upstream_total=?,remote_version=?,unchanged=? WHERE id=?",
            (info.get("total"), info.get("version"), bool(info.get("unchanged")), jid),
        )


def finish(db, jid, p):
    catalog.manifest(db, jid)
    prepare = p["source"] == "local" and p.get("prepare_index", False)
    if prepare:
        from paperhub.discovery import store as discovery

        discovery.init(db)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        n, errors = c.execute(
            "SELECT count(*),count(CASE WHEN state='failed' THEN 1 END) FROM harvest_items WHERE job=?",
            (jid,),
        ).fetchone()
        summary = {}
        if p["source"] == "local":
            skipped = c.execute(
                "SELECT skipped_pdf FROM harvest_runs WHERE id=?", (jid,)
            ).fetchone()[0]
            cached, checked = c.execute(
                """SELECT count(CASE WHEN action='cached' THEN 1 END),
                          count(CASE WHEN lower(substr(key,-4))='.pdf' AND action IS NOT 'cached' THEN 1 END)
                   FROM harvest_items WHERE job=?""",
                (jid,),
            ).fetchone()
            n += skipped
            summary.update(
                skipped_pdf=skipped + cached,
                checked_pdf=checked,
                full=bool(p.get("full")),
            )
        status = ("partial" if errors < n else "failed") if errors else "success"
        summary.update(found=n, failed=errors)
        if prepare and n > errors:
            from paperhub.discovery.index import reusable_edition

            reused = reusable_edition(c, jid)
            if reused:
                summary["reused_index"] = reused
            else:
                summary["index_job"] = discovery.enqueue_scan(c, jid)
        if status == "success" and p["source"] == "zotero":
            scope = sources.collection_scope(p)
            run = c.execute(
                "SELECT remote_version,unchanged FROM harvest_runs WHERE id=?", (jid,)
            ).fetchone()
            prev = c.execute(
                "SELECT version FROM zotero_collections WHERE scope=?", (scope,)
            ).fetchone()
            if not run["unchanged"] and (not prev or prev[0] <= run["remote_version"]):
                c.execute("DELETE FROM zotero_seeds WHERE scope=?", (scope,))
                for item in c.execute(
                    "SELECT key,paper_id,payload FROM harvest_items WHERE job=?", (jid,)
                ):
                    c.execute(
                        "INSERT INTO zotero_seeds VALUES(?,?,?,?)",
                        (
                            scope,
                            item["key"],
                            item["paper_id"],
                            json.loads(item["payload"])["data"].get("dateAdded"),
                        ),
                    )
                c.execute(
                    "INSERT OR REPLACE INTO zotero_collections VALUES(?,?)",
                    (scope, run["remote_version"]),
                )
        if p["source"] == "conference":
            if c.execute(
                "SELECT pause_requested FROM harvest_runs WHERE id=?", (jid,)
            ).fetchone()[0]:
                raise conferences.Paused()
            summary["ready"] = c.execute(
                "SELECT count(*) FROM harvest_items WHERE job=? AND pdf='ready'", (jid,)
            ).fetchone()[0]
            c.execute("UPDATE harvest_runs SET live=NULL WHERE id=?", (jid,))
        c.execute(
            "UPDATE jobs SET status=?,progress=1,finished_at=?,result_json=?,error_msg=? WHERE id=?",
            (
                status,
                utc_now(),
                json.dumps(summary),
                f"{errors} 条失败" if errors else None,
                jid,
            ),
        )


class ConferenceDB(LitReviewDB):
    """Worker-only connection owned and closed by run_one."""

    def __init__(self, path, connection):
        super().__init__(path)
        self.connection = connection

    def connect(self):
        return self.connection


def drain(db, jid, p):
    conference = p["source"] == "conference"
    while True:
        with db.connect() as c:
            items = c.execute(
                "SELECT * FROM harvest_items WHERE job=? AND state='pending' ORDER BY key LIMIT 50",
                (jid,),
            ).fetchall()
        if not items:
            break
        for item in items:
            if conference:
                conferences.checkpoint(
                    db, jid, dict(phase="metadata", title=item["title"])
                )
            try:
                pid, action, pdf = ingest.process(db, jid, p, item)
            except conferences.Paused:
                raise
            except Exception as exc:
                with db.connect() as c:
                    c.execute(
                        """UPDATE harvest_items SET state='failed',error=?,
                                 pdf=CASE WHEN pdf='pending' AND paper_id IS NOT NULL THEN 'failed' ELSE pdf END
                                 WHERE job=? AND key=?""",
                        (str(exc), jid, item["key"]),
                    )
            else:
                with db.connect() as c:
                    c.execute(
                        "UPDATE harvest_items SET state='done',paper_id=?,action=COALESCE(?,action),pdf=?,error=NULL WHERE job=? AND key=?",
                        (pid, action, pdf, jid, item["key"]),
                    )
                    c.execute(
                        "UPDATE harvest_runs SET last_key=? WHERE id=?",
                        (item["key"], jid),
                    )


def run_one(db):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("""SELECT j.id,j.input_json,h.enumerated,h.check_scope,h.filled FROM jobs j JOIN harvest_runs h ON h.id=j.id
                         WHERE status='pending' ORDER BY j.id LIMIT 1""").fetchone()
        if not row:
            return False
        jid = row["id"]
        c.execute(
            "UPDATE jobs SET status='running',started_at=COALESCE(started_at,?) WHERE id=?",
            (utc_now(), jid),
        )
    p = json.loads(row["input_json"])
    try:
        if "mirror_root" in p:
            raise ValueError("请通过论文采集重新扫描目录")
        if p["source"] == "local":
            p["root"] = catalog.validate_root(db, p["root"])
            if not p.get("source_id"):
                with db.connect() as c:
                    p = catalog.register(c, p)
                    c.execute(
                        "INSERT OR REPLACE INTO vault_runs VALUES(?,?)",
                        (jid, p["source_id"]),
                    )
            p["_history"] = evidence.browser_records(p.get("history"), p["root"])
        conference = p["source"] == "conference"
        if conference and row["filled"]:
            p["download_pdf"] = True
            if row["check_scope"] is not None:
                conferences.check_files(db, jid, p, row["check_scope"])
        if not row["enumerated"]:
            stage(db, jid, p)
        if conference:
            # Keep prepared statements for the whole edition. Each item still
            # commits on its own, and no transaction spans an HTTP request.
            with db.connect() as connection:
                drain(ConferenceDB(db.path, connection), jid, p)
        else:
            drain(db, jid, p)
        finish(db, jid, p)
    except conferences.Paused:
        with db.connect() as c:
            c.execute("UPDATE jobs SET status='paused' WHERE id=?", (jid,))
            c.execute(
                "UPDATE harvest_runs SET pause_requested=0,live=NULL WHERE id=?", (jid,)
            )
    except Exception as exc:
        with db.connect() as c:
            c.execute(
                "UPDATE harvest_runs SET pause_requested=0,live=NULL WHERE id=?", (jid,)
            )
            c.execute(
                "UPDATE jobs SET status='failed',error_msg=?,finished_at=? WHERE id=?",
                (str(exc), utc_now(), jid),
            )
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--parent-pipe", action="store_true")
    args = parser.parse_args()
    if args.parent_pipe:

        def watch():
            sys.stdin.buffer.read()
            os._exit(0)

        threading.Thread(target=watch, daemon=True).start()
    from paperhub.discovery import store as discovery

    db = LitReviewDB(args.db)
    discovery.init(db)
    while True:
        with workspace_lock(db.path) as locked:
            if locked:
                recover(db)
                discovery.recover(db)
                next_radar_check = 0
                while True:
                    try:
                        store.tick(db)
                        if time.monotonic() >= next_radar_check:
                            discovery.schedule(db)
                            next_radar_check = time.monotonic() + 30
                        harvested = run_one(db)
                        analyzed = discovery.run_one(db, background=True)
                        if not harvested and not analyzed:
                            time.sleep(0.8)
                    except Exception:
                        logging.exception("采集 worker")
                        time.sleep(2)
        time.sleep(1)


if __name__ == "__main__":
    main()
