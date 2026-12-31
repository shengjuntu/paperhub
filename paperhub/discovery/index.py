"""Build immutable bilingual BM25/cluster editions, then switch one workspace pointer."""

import hashlib
import math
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
from paperhub.plugins.tokenizer import tokenize, tokenize_stream

from . import store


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


def workspace_signature(c):
    """Identify changed inputs without reopening any source PDF or repeating tokenization."""
    h = hashlib.sha256()
    for sql in (
        "SELECT id,title,abstract,published_at FROM papers ORDER BY id",
        "SELECT id,paper_id,path,size_bytes,sha256,mtime,parse_status,managed_rel FROM paper_files ORDER BY id",
        "SELECT file_id,max(id) FROM paper_parse_runs WHERE status='success' GROUP BY file_id ORDER BY file_id",
    ):
        for row in c.execute(sql):
            h.update(json.dumps(tuple(row), ensure_ascii=False).encode())
    return h.hexdigest()


def reusable_edition(c, batch):
    from paperhub.storage import available

    row = c.execute("""SELECT e.job,e.path,d.snapshot FROM search_active a JOIN search_editions e ON a.job=e.job
                       JOIN discovery_jobs d ON d.id=e.job""").fetchone()
    if not row or not available(row["path"]):
        return None
    # A previous metadata-only build must never suppress a requested text extraction.
    if c.execute(
        """SELECT 1 FROM harvest_items h JOIN paper_files f ON (h.vault_file=f.id OR (h.vault_file IS NULL AND f.path=h.key))
        WHERE h.job=? AND h.state='done' AND f.file_type IN ('pdf','txt','md')
        AND coalesce(f.parse_status,'pending')='pending' LIMIT 1""",
        (batch,),
    ).fetchone():
        return None
    snapshot = json.loads(row["snapshot"] or "{}")
    if snapshot.get("clusters") is None and snapshot.get("signature") == workspace_signature(c):
        return row["job"]
    return None


def fill_documents(c, db, params):
    c.executescript("""CREATE TABLE docs(id INTEGER PRIMARY KEY,title TEXT,filename TEXT,path TEXT,
      pages INTEGER,size_bytes INTEGER,cluster INTEGER,year INTEGER,text TEXT,text_len INTEGER,status TEXT,
      file_id INTEGER,basis TEXT); CREATE TABLE cluster_terms(id INTEGER PRIMARY KEY,terms TEXT);""")
    from .pages import current_pages

    with db.connect() as master:
        master.execute("BEGIN")
        for p in master.execute("SELECT id,title,abstract,published_at FROM papers ORDER BY id"):
            pid = p["id"]
            file = master.execute(
                "SELECT * FROM paper_files WHERE paper_id=? ORDER BY id LIMIT 1", (pid,)
            ).fetchone()
            fid = file["id"] if file else None
            path = file["path"] if file else ""
            size = (file["size_bytes"] if file else 0) or 0
            title = p["title"] or ""
            body = ""
            pages = 0
            cluster = None
            basis = "题录"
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
            c.execute(
                "INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, title, fname, path, pages, size, cluster, year, body, len(body), "ok", fid, basis),
            )

        return workspace_signature(master)


def progress(db, jid, percent, **details):
    with db.connect() as c:
        c.execute("UPDATE jobs SET progress=? WHERE id=?", (percent, jid))
        c.execute(
            "UPDATE discovery_jobs SET result=? WHERE id=?", (json.dumps(details, ensure_ascii=False), jid)
        )


def parse_pending(db, jid, batch=None):
    from litreview_runtime.parse_pipeline import parse_file_to_store

    sql = """SELECT f.id,disk_path(f.path,f.managed_rel) path,f.paper_id FROM paper_files f
        WHERE f.paper_id IS NOT NULL AND f.file_type IN ('pdf','txt','md')
        AND (f.parse_status IS NULL OR f.parse_status='pending')"""
    args = ()
    if batch:
        sql += """ AND (EXISTS (SELECT 1 FROM harvest_items h WHERE h.job=? AND h.vault_file=f.id AND h.state='done')
               OR EXISTS (SELECT 1 FROM harvest_items h WHERE h.job=? AND h.vault_file IS NULL AND h.key=f.path AND h.state='done'))"""
        args = (batch, batch)
    with db.connect() as c:
        files = c.execute(sql + " ORDER BY f.id", args).fetchall()
    parsed = failed = empty = 0
    errors = []
    last = 0
    for i, f in enumerate(files):
        if time.monotonic() - last > 1:
            progress(
                db, jid, 0.6 * i / len(files), stage="解析文件", completed=i, total=len(files), failed=failed
            )
            last = time.monotonic()
        try:
            result = parse_file_to_store(
                db,
                file_id=f["id"],
                path=Path(f["path"]),
                paper_id=f["paper_id"],
                backend_name="simple",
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


def cluster(c, k):
    if k == 0:
        return
    import numpy as np
    from sklearn.cluster import KMeans, MiniBatchKMeans
    from sklearn.feature_extraction.text import TfidfVectorizer
    from threadpoolctl import threadpool_limits

    ids = [r[0] for r in c.execute("SELECT docid FROM docstats WHERE doclen>0 ORDER BY docid")]
    if not ids:
        return
    auto = k is None
    if auto:
        k = min(len(ids), 40, max(2, round(math.sqrt(len(ids)))))
    elif k > len(ids):
        raise ValueError(f"仅 {len(ids)} 篇有可用词项，请选自动聚类或将分组数调小。")
    vectorizer = TfidfVectorizer(analyzer=tokenize, max_features=24000, sublinear_tf=True, dtype=np.float32)
    matrix = vectorizer.fit_transform(
        r[0] for r in c.execute("SELECT text FROM docs JOIN docstats ON id=docid WHERE doclen>0 ORDER BY id")
    )
    # Duplicate inputs (e.g. proceedings with only a shared title) cannot form separate themes.
    # Stop as soon as there are enough distinct vectors, even on a very large corpus.
    matrix.sort_indices()
    distinct_rows = set()
    for i in range(matrix.shape[0]):
        left, right = matrix.indptr[i : i + 2]
        distinct_rows.add((matrix.indices[left:right].tobytes(), matrix.data[left:right].tobytes()))
        if len(distinct_rows) >= k:
            break
    k = min(k, len(distinct_rows))
    names = vectorizer.get_feature_names_out()
    with threadpool_limits(limits=1):
        if len(ids) <= 512:
            model = KMeans(n_clusters=k, random_state=42, n_init=10)
        else:
            model = MiniBatchKMeans(
                n_clusters=k, random_state=42, n_init=3, batch_size=min(1024, len(ids)), reassignment_ratio=0
            )
        labels = model.fit_predict(matrix)
        background = np.asarray(matrix.mean(axis=0)).ravel()
    c.executemany("UPDATE docs SET cluster=? WHERE id=?", ((int(l), pid) for l, pid in zip(labels, ids)))
    for i, center in enumerate(model.cluster_centers_):
        # Prefer words characteristic of this group over vocabulary shared by the entire library.
        distinct = center - background
        weights = distinct if np.any(distinct > 1e-6) and k > 1 else center
        terms = [str(names[n]) for n in weights.argsort()[::-1][:10] if weights[n] > 1e-6]
        c.execute("INSERT INTO cluster_terms VALUES(?,?)", (i, json.dumps(terms, ensure_ascii=False)))
    c.execute("CREATE INDEX members ON docs(cluster,text_len DESC,id)")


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


def publish(db, jid, params):
    details = parse_pending(db, jid, params.get("batch")) if params.get("parse_pending") else {}
    progress(db, jid, 0.62, stage="收集题录与正文", **details)
    directory = db.path.resolve().parent / (
        "search-" + hashlib.sha256(db.path.name.encode()).hexdigest()[:12]
    )
    directory.mkdir(exist_ok=True)
    final = directory / f"edition-{jid}.sqlite3"
    with TemporaryDirectory(dir=directory) as tmp:
        staged = Path(tmp) / "search.db"
        with closing(sqlite3.connect(staged)) as c:
            signature = fill_documents(c, db, params)
            progress(db, jid, 0.70, stage="建立全文索引", **details)
            count = build_postings(c, c.execute("SELECT id,text FROM docs ORDER BY id"))
            if not count:
                raise ValueError("工作区还没有论文，请先采集或扫描目录。")
            full = c.execute("SELECT count(*) FROM docs WHERE pages>0").fetchone()[0]
            progress(db, jid, 0.88, stage="主题聚类", **details)
            cluster(c, params.get("clusters"))
            k = c.execute("SELECT count(distinct cluster) FROM docs").fetchone()[0]
            c.commit()
            if (
                c.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or count != c.execute("SELECT count(*) FROM docs").fetchone()[0]
            ):
                raise ValueError("索引校验失败")
        os.replace(staged, final)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO search_editions VALUES(?,?,?,?,?)", (jid, str(final), count, k, utc_now()))
        c.execute("INSERT OR REPLACE INTO search_active VALUES(1,?)", (jid,))
        store.finish(
            c,
            jid,
            {"documents": count, "clusters": k, "fulltext": full, **details},
            {**params, "signature": signature},
        )


def edition(db):
    with db.connect() as c:
        row = c.execute("SELECT path FROM search_editions e JOIN search_active a ON e.job=a.job").fetchone()
    return row[0] if row else None


def search_file(path, query, **filters):
    with SearchEngine(path) as engine, closing(readonly(path)) as ro:
        result = engine.search(query, **filters)
        for hit in result["results"]:
            hit.update(
                dict(
                    ro.execute(
                        "SELECT id paper_id,title,file_id,basis FROM docs WHERE id=?", (hit["id"],)
                    ).fetchone()
                )
            )
    return result
