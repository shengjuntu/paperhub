"""Incremental BM25 maintenance with independent topic model versions."""

import time
import json
import os
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from litreview_runtime.db import utc_now

from paperhub.storage import readonly
from paperhub.plugins.bm25 import SearchEngine
from paperhub.plugins.tokenizer import tokenize_stream

from . import store, changes, groups


def build_postings(c, documents):
    c.executescript("""
        CREATE TABLE terms(term TEXT PRIMARY KEY,df INTEGER);
        CREATE TABLE docstats(docid INTEGER PRIMARY KEY,doclen INTEGER);
        CREATE TABLE postings(term TEXT,docid INTEGER,tf INTEGER);
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
    """)
    total = count = 0
    for docid, text in documents:
        tf = Counter(tokenize_stream(text))
        length = sum(tf.values())
        c.execute("INSERT INTO docstats VALUES(?,?)", (docid, length))
        c.executemany("INSERT INTO postings VALUES(?,?,?)", ((t, docid, n) for t, n in tf.items()))
        total += length
        count += 1
    c.execute("CREATE INDEX postings_term ON postings(term)")
    c.execute("CREATE INDEX postings_doc ON postings(docid)")
    c.execute("INSERT INTO terms SELECT term,count(*) FROM postings GROUP BY term")
    c.executemany(
        "INSERT INTO meta VALUES(?,?)",
        {
            "N": count,
            "avgdl": total / count if count else 0,
            "total_tokens": total,
            "build_time": utc_now(),
        }.items(),
    )
    return count


def document(master, p):
    from .pages import current_pages

    pages, basis = 0, "题录"
    pid = p["id"]
    file = master.execute(
        "SELECT * FROM paper_files WHERE paper_id=? ORDER BY id LIMIT 1", (pid,)
    ).fetchone()
    fid = file["id"] if file else None
    path = file["path"] if file else ""
    size = (file["size_bytes"] if file else 0) or 0
    title = p["title"] or ""
    fr, texts = current_pages(master, pid)
    body = title + "\n" + (p["abstract"] or "")
    if texts:
        body += "\n" + "\n".join(r["text"] for r in texts)
        fid, path, size = fr["id"], fr["path"], fr["size_bytes"] or 0
        pages, basis = len(texts), "已解析页"
    fname = Path(path).name if path else title
    try:
        year = int((p["published_at"] or "")[:4])
    except ValueError:
        year = SearchEngine._extract_year(fname)
    if not year:
        h = master.execute(
            """SELECT json_extract(j.input_json,'$.year') FROM harvest_items i JOIN jobs j ON j.id=i.job
            WHERE i.paper_id=? AND j.kind='collect_conference' ORDER BY j.id DESC LIMIT 1""",
            (pid,),
        ).fetchone()
        year = h[0] if h else None
    return (pid, title, fname, path, pages, size, None, year, body, len(body), "ok", fid, basis)


def fill_documents(c, master):
    c.executescript("""CREATE TABLE docs(id INTEGER PRIMARY KEY,title TEXT,filename TEXT,path TEXT,
      pages INTEGER,size_bytes INTEGER,cluster INTEGER,year INTEGER,text TEXT,text_len INTEGER,status TEXT,
      file_id INTEGER,basis TEXT);""")
    for p in master.execute("SELECT id,title,abstract,published_at FROM papers ORDER BY id"):
        c.execute("INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", document(master, p))


def progress(db, jid, percent, **details):
    with db.connect() as c:
        c.execute("UPDATE jobs SET progress=? WHERE id=?", (percent, jid))
        c.execute(
            "UPDATE discovery_jobs SET result=? WHERE id=?", (json.dumps(details, ensure_ascii=False), jid)
        )


def parse_pending(db, jid, batch=None, *, pdf_worker=False):
    from litreview_runtime.parse_pipeline import parse_file_to_store
    from paperhub.reading import default_backend

    sql = """SELECT f.id,disk_path(f.path,f.managed_rel) path,f.paper_id FROM paper_files f
        WHERE f.paper_id IS NOT NULL AND f.file_type IN ('pdf','txt','md')
        AND (f.parse_status IS NULL OR f.parse_status='pending')"""
    args = ()
    if pdf_worker:
        sql += " AND f.file_type!='pdf'"
    if batch:
        batches = json.dumps(batch if isinstance(batch, list) else [batch])
        sql += """ AND (EXISTS (SELECT 1 FROM harvest_items h WHERE h.job IN (SELECT value FROM json_each(?))
                    AND h.vault_file=f.id AND h.state='done')
               OR EXISTS (SELECT 1 FROM harvest_items h WHERE h.job IN (SELECT value FROM json_each(?))
                    AND h.vault_file IS NULL AND h.key=f.path AND h.state='done'))"""
        args = (batches, batches)
    with db.connect() as c:
        files = c.execute(sql + " ORDER BY f.id", args).fetchall()
    parsed = failed = empty = 0
    errors = []
    last = 0
    for i, f in enumerate(files):
        if time.monotonic() - last > 1:
            progress(
                db,
                jid,
                0.6 * i / len(files),
                stage="解析文件",
                completed=i,
                total=len(files),
                failed=failed,
            )
            last = time.monotonic()
        try:
            result = parse_file_to_store(
                db,
                file_id=f["id"],
                path=Path(f["path"]),
                paper_id=f["paper_id"],
                backend_name=default_backend() if f["path"].lower().endswith(".pdf") else "simple",
                num_workers=1,
                ocr_enabled=False,
            )
            if result["status"] != "success":
                raise ValueError(result.get("error_msg") or "无法解析")
            if result["chunk_count"]:
                parsed += 1
            else:
                empty += 1
        except Exception as exc:
            failed += 1
            if len(errors) < 8:
                errors.append({"file_id": f["id"], "reason": str(exc)[:260]})
    return dict(parsed=parsed, failed=failed, empty=empty, errors=errors)


def clusters(path):
    if not path:
        return []
    with closing(readonly(path)) as ro:
        return [
            dict(id=r[0], size=r[1], keywords=json.loads(r[2] or "[]"))
            for r in ro.execute("""SELECT d.cluster,count(*),ct.terms FROM docs d
              LEFT JOIN cluster_terms ct ON d.cluster=ct.id WHERE d.cluster IS NOT NULL
              GROUP BY d.cluster ORDER BY count(*) DESC,d.cluster""")
        ]


def edition(db):
    with db.connect() as c:
        row = c.execute("SELECT path FROM search_editions e JOIN search_active a ON e.job=a.job").fetchone()
    return row[0] if row else None


def search_file(path, query, **filters):
    with SearchEngine(path) as engine:
        result = engine.search(query, **filters)
        ro = engine.connection
        for hit in result["results"]:
            hit.update(
                dict(
                    ro.execute(
                        "SELECT id paper_id,title,file_id,basis FROM docs WHERE id=?", (hit["id"],)
                    ).fetchone()
                )
            )
    return result


def meta(c):
    return dict(c.execute("SELECT key,value FROM meta"))


def save_meta(c, **values):
    c.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", values.items())


def current(c):
    return c.execute("""SELECT e.job,e.path FROM search_editions e
                      JOIN search_active a ON e.job=a.job""").fetchone()


def live(path):
    from paperhub.storage import IndexUnavailable

    try:
        with closing(readonly(path)) as c:
            return meta(c).get("schema") == "2"
    except (IndexUnavailable, sqlite3.DatabaseError):
        return False


def reusable_edition(c, batch):
    """No-op for a clean checkpoint, even if old download dates were corrected."""
    row = current(c)
    if not row or not live(row["path"]):
        return None
    if c.execute(
        """SELECT 1 FROM harvest_items h JOIN paper_files f ON (h.vault_file=f.id OR
            (h.vault_file IS NULL AND f.path=h.key)) WHERE h.job=? AND h.state='done'
            AND f.file_type IN ('pdf','txt','md') AND coalesce(f.parse_status,'pending')='pending' LIMIT 1""",
        (batch,),
    ).fetchone():
        return None
    with closing(readonly(row["path"])) as ro:
        mark = meta(ro)
        if int(mark["seq"]) != changes.clock(c):
            return None
        if c.execute("SELECT automatic FROM search_policy").fetchone()[0]:
            state = groups.state(ro, changes.threshold(c))
            if state["pending"] or state["added"] >= state["trigger"]:
                return None
        return row["job"]


def remove_terms(c, pid):
    c.execute("UPDATE terms SET df=df-1 WHERE term IN (SELECT term FROM postings WHERE docid=?)", (pid,))
    c.execute("DELETE FROM terms WHERE df=0 AND term IN (SELECT term FROM postings WHERE docid=?)", (pid,))
    c.execute("DELETE FROM postings WHERE docid=?", (pid,))
    c.execute("DELETE FROM docstats WHERE docid=?", (pid,))


def add_terms(c, pid, text):
    counts = Counter(tokenize_stream(text))
    length = sum(counts.values())
    c.execute("INSERT INTO docstats VALUES(?,?)", (pid, length))
    c.executemany("INSERT INTO postings VALUES(?,?,?)", ((t, pid, n) for t, n in counts.items()))
    c.executemany(
        """INSERT INTO terms VALUES(?,1) ON CONFLICT(term) DO UPDATE SET df=df+1""",
        ((term,) for term in counts),
    )
    return length


def update_delta(c, master, jid, seq):
    saved = meta(c)
    count, total, full = int(saved["N"]), int(saved["total_tokens"]), int(saved["fulltext"])
    ids = changes.dirty(master, int(saved["seq"]))
    indexed = removed = inserted = 0
    for pid in ids:
        paper = master.execute(
            "SELECT id,title,abstract,published_at FROM papers WHERE id=?", (pid,)
        ).fetchone()
        old = c.execute(
            """SELECT d.text,d.pages,d.cluster,s.doclen FROM docs d
                           JOIN docstats s ON s.docid=d.id WHERE d.id=?""",
            (pid,),
        ).fetchone()
        doc = document(master, paper) if paper else None
        if old and doc and old[0] == doc[8]:
            full += int(doc[4] > 0) - int(old[1] > 0)
            c.execute(
                "UPDATE docs SET title=?,filename=?,path=?,pages=?,size_bytes=?,year=?,file_id=?,basis=? WHERE id=?",
                (*doc[1:6], doc[7], doc[11], doc[12], pid),
            )
            continue
        if old:
            remove_terms(c, pid)
            total -= old[3]
            count -= 1
            full -= int(old[1] > 0)
            c.execute("DELETE FROM docs WHERE id=?", (pid,))
        if doc:
            c.execute("INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", doc)
            total += add_terms(c, pid, doc[8])
            count += 1
            full += int(doc[4] > 0)
            indexed += 1
            inserted += int(old is None)
            c.execute("INSERT OR IGNORE INTO topic_dirty VALUES(?)", (pid,))
            c.execute(
                """INSERT OR IGNORE INTO topic_growth SELECT ?
                         WHERE NOT EXISTS(SELECT 1 FROM topic_base WHERE id=?)""",
                (pid, pid),
            )
        else:
            removed += int(old is not None)
            c.execute("DELETE FROM topic_growth WHERE id=?", (pid,))
            c.execute("DELETE FROM topic_dirty WHERE id=?", (pid,))
    if min(count, total, full) < 0 or full > count:
        raise ValueError("索引统计异常，请重建全文索引")
    if ids:
        save_meta(
            c,
            N=count,
            total_tokens=total,
            avgdl=total / count if count else 0,
            fulltext=full,
            seq=seq,
            index_job=jid,
            updated_at=utc_now(),
        )
    return dict(
        index_mode="incremental", indexed=indexed, inserted=inserted, removed=removed, examined=len(ids)
    )


def group_update(c, jid, params, automatic, first):
    legacy = params.get("mode") == "legacy"
    if legacy or (automatic and first):
        requested = params.get("clusters")
        trained = groups.fit(c, jid, requested)
        return dict(cluster_mode="fit" if trained else "off", trained=trained, assigned=0)
    if not automatic:
        return dict(cluster_mode="paused", trained=0, assigned=0)
    assigned = groups.assign(c)
    return dict(cluster_mode="assign" if assigned else "unchanged", trained=0, assigned=assigned)


def summary(c, bp):
    stats = meta(c)
    state = groups.state(c, bp)
    return dict(
        documents=int(stats["N"]),
        fulltext=int(stats["fulltext"]),
        index_job=int(stats["index_job"]),
        clusters=c.execute("SELECT count(distinct cluster) FROM docs").fetchone()[0],
        seq=int(stats["seq"]),
        topics=state,
    )


def policy(c):
    row = c.execute("SELECT threshold_bp,automatic FROM search_policy WHERE id=1").fetchone()
    return row[0], bool(row[1])


def needs_training(state):
    return bool(
        state and (state["added"] >= state["trigger"] or (state["pending"] and not state["model_job"]))
    )


def queue_model(c, edition_id, state):
    if policy(c)[1] and needs_training(state):
        return store.enqueue_in(c, "cluster_rebuild", {"edition": edition_id, "automatic": True}, None)


def publish(db, jid, params):
    params = dict(params)
    params.setdefault(
        "mode", "legacy" if params.get("clusters") is not None and "batch" not in params else "incremental"
    )
    details = (
        parse_pending(db, jid, params.get("batches", params.get("batch")), pdf_worker=params.get("pdf_worker", False))
        if params.get("parse_pending")
        else {}
    )
    progress(db, jid, 0.62, stage="更新变更论文", **details)
    directory = store.search_root(db)
    directory.mkdir(exist_ok=True)
    with db.connect() as master, TemporaryDirectory(dir=directory) as tmp:
        master.execute("BEGIN")
        seq = changes.clock(master)
        bp, automatic = policy(master)
        active = current(master)
        previous = active["path"] if active else None
        modern = previous and live(previous)
        incremental = params["mode"] == "incremental" and modern
        target_id = active["job"] if incremental else jid
        target = Path(previous) if incremental else directory / f"edition-{jid}.sqlite3"
        work = target if incremental else Path(tmp) / "search.db"
        with closing(sqlite3.connect(work, timeout=30)) as c:
            if incremental:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("BEGIN IMMEDIATE")
                details.update(update_delta(c, master, jid, seq))
            else:
                fill_documents(c, master)
                progress(db, jid, 0.70, stage="建立全文索引", **details)
                count = build_postings(c, c.execute("SELECT id,text FROM docs ORDER BY id"))
                if not count:
                    raise ValueError("工作区还没有论文，请先采集或扫描目录。")
                full = c.execute("SELECT count(*) FROM docs WHERE pages>0").fetchone()[0]
                groups.schema(c)
                save_meta(c, schema=2, seq=seq, index_job=jid, updated_at=utc_now(), fulltext=full)
                details.update(index_mode="full", indexed=count, examined=count, removed=0)
                if modern and params["mode"] == "rebuild":
                    with closing(readonly(previous)) as old:
                        old.execute("BEGIN")
                        groups.inherit(c, old, changes.dirty(master, int(meta(old)["seq"])))
            progress(db, jid, 0.88, stage="更新主题归属", **details)
            first = not c.execute("SELECT 1 FROM topic_model").fetchone()
            c.execute("SAVEPOINT groups_update")
            try:
                details.update(group_update(c, jid, params, automatic, first))
            except Exception as exc:
                c.execute("ROLLBACK TO groups_update")
                if params["mode"] == "legacy":
                    raise
                details.update(cluster_mode="failed", cluster_error=str(exc), trained=0, assigned=0)
            c.execute("RELEASE groups_update")
            details.update(summary(c, bp))
            if not incremental and c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("索引校验失败")
            c.commit()
        if not incremental:
            os.replace(work, target)

    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if not incremental:
            c.execute(
                "INSERT INTO search_editions VALUES(?,?,?,?,?)",
                (jid, str(target), details["documents"], details["clusters"], utc_now()),
            )
            c.execute("INSERT OR REPLACE INTO search_active VALUES(1,?)", (jid,))
        else:
            c.execute(
                "UPDATE search_editions SET docs=?,clusters=? WHERE job=?",
                (details["documents"], details["clusters"], target_id),
            )
        if not details.get("cluster_error") and details["cluster_mode"] != "off":
            details["cluster_job"] = queue_model(c, target_id, details["topics"])
        details["edition"] = target_id
        store.finish(c, jid, details, {**params, "seq": seq})


def recluster(db, jid, params):
    """Run as a separate job. A fitting failure leaves scores and existing labels intact."""
    with db.connect() as master:
        active = current(master)
        bp, automatic = policy(master)
    if not active or active["job"] != params["edition"] or not live(active["path"]):
        raise ValueError("索引版本已变化，请在当前版本重新聚类")
    progress(db, jid, 0.1, stage="按现有词频重新聚类")
    with closing(sqlite3.connect(active["path"], timeout=30)) as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("BEGIN IMMEDIATE")
        state = groups.state(c, bp)
        if params.get("automatic") and (
            not automatic or (state["model_job"] and not needs_training(state))
        ):
            mode, trained = "unchanged", 0
        else:
            requested = params.get("clusters", state["requested"])
            trained = groups.fit(c, jid, requested)
            mode = "fit"
        details = dict(
            **summary(c, bp),
            index_mode="unchanged",
            indexed=0,
            cluster_mode=mode,
            trained=trained,
            assigned=0,
            edition=active["job"],
        )
        c.commit()
    with db.connect() as c:
        c.execute("UPDATE search_editions SET clusters=? WHERE job=?", (details["clusters"], active["job"]))
        store.finish(c, jid, details, params)
