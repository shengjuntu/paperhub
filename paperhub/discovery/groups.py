"""Train versioned topic models from term counts, then project only changed documents."""

from __future__ import annotations

from array import array
import json
import math

from litreview_runtime.db import utc_now


def schema(c):
    c.executescript("""
        CREATE TABLE topic_model(id INTEGER PRIMARY KEY CHECK(id=1),job INTEGER,trained_at TEXT,
            requested INTEGER,base INTEGER,k INTEGER,terms TEXT,idf BLOB,centers BLOB);
        CREATE TABLE topic_base(id INTEGER PRIMARY KEY);
        CREATE TABLE topic_growth(id INTEGER PRIMARY KEY);
        CREATE TABLE topic_dirty(id INTEGER PRIMARY KEY);
        CREATE TABLE cluster_terms(id INTEGER PRIMARY KEY,terms TEXT);
        CREATE INDEX members ON docs(cluster,text_len DESC,id);
    """)


def state(c, bp):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE name='topic_model'").fetchone():
        return None
    row = c.execute("SELECT job,trained_at,requested,base,k FROM topic_model").fetchone()
    base = row[3] if row else 0
    growth = c.execute("SELECT count(*) FROM topic_growth").fetchone()[0]
    pending = c.execute("SELECT count(*) FROM topic_dirty").fetchone()[0]
    return dict(
        model_job=row[0] if row else None,
        trained_at=row[1] if row else None,
        requested=row[2] if row else None,
        model_groups=row[4] if row else 0,
        baseline=base,
        added=growth,
        trigger=max(1, (base * bp + 9999) // 10000),
        pending=pending,
        unassigned=c.execute("SELECT count(*) FROM docs WHERE cluster IS NULL").fetchone()[0],
    )


def inherit(c, old, changed):
    """Keep the previous model during a manual rebuild of the text index."""
    for table in ("topic_model", "topic_base", "cluster_terms"):
        for row in old.execute(f"SELECT * FROM {table}"):
            c.execute(f"INSERT INTO {table} VALUES({','.join('?' for _ in row)})", tuple(row))
    c.execute("INSERT INTO topic_growth SELECT id FROM docs WHERE id NOT IN (SELECT id FROM topic_base)")
    # A manual text rebuild must not move unchanged papers or reset growth.
    pending = set(changed)
    pending.update(r[0] for r in old.execute("SELECT id FROM topic_dirty"))
    c.executemany(
        "UPDATE docs SET cluster=? WHERE id=?",
        (
            (label, pid)
            for pid, label in old.execute("SELECT id,cluster FROM docs")
            if pid not in pending and label is not None
        ),
    )
    c.executemany("INSERT INTO topic_dirty SELECT id FROM docs WHERE id=?", ((pid,) for pid in pending))


def _matrix(c, ids, names, idf=None):
    import numpy as np
    from scipy.sparse import csr_matrix
    from sklearn.preprocessing import normalize

    vocab = {term: i for i, term in enumerate(names)}
    columns, counts, offsets = array("i"), array("f"), [0]
    for pid in ids:
        for term, tf in c.execute("SELECT term,tf FROM postings WHERE docid=?", (pid,)):
            j = vocab.get(term)
            if j is not None:
                columns.append(j)
                counts.append(tf)
        offsets.append(len(columns))
    mat = csr_matrix((np.asarray(counts, dtype=np.float32), columns, offsets), shape=(len(ids), len(names)))
    mat.sort_indices()
    if idf is None:
        df = np.bincount(mat.indices, minlength=len(names))
        idf = (1 + np.log((1 + len(ids)) / (1 + df))).astype("<f4")
    mat.data = (1 + np.log(mat.data)) * idf[mat.indices]
    return normalize(mat, copy=False), idf


def fit(c, job, requested):
    """Refit from indexed term counts. No PDF parsing, tokenization, or BM25 updates."""
    import numpy as np
    from sklearn.cluster import KMeans, MiniBatchKMeans
    from threadpoolctl import threadpool_limits

    ids = [r[0] for r in c.execute("SELECT docid FROM docstats WHERE doclen>0 ORDER BY docid")]
    if ids and requested and requested > len(ids):
        raise ValueError(f"仅 {len(ids)} 篇有可用词项，请选自动聚类或将分组数调小。")
    c.execute("UPDATE docs SET cluster=NULL WHERE cluster IS NOT NULL")
    for table in ("topic_model", "topic_base", "cluster_terms", "topic_growth", "topic_dirty"):
        c.execute(f"DELETE FROM {table}")
    if not ids or requested == 0:
        return 0
    c.execute("INSERT INTO topic_base SELECT docid FROM docstats")
    base = c.execute("SELECT count(*) FROM topic_base").fetchone()[0]
    names = [
        r[0]
        for r in c.execute("SELECT term FROM postings GROUP BY term ORDER BY sum(tf) DESC,term LIMIT 24000")
    ]
    matrix, idf = _matrix(c, ids, names)
    keep = np.flatnonzero(np.diff(matrix.indptr))
    if len(keep) != len(ids):
        matrix = matrix[keep]
        ids = [ids[i] for i in keep]
    k = min(len(ids), requested or min(40, max(2, round(math.sqrt(len(ids))))))
    distinct = set()
    for i in range(len(ids)):
        lo, hi = matrix.indptr[i : i + 2]
        distinct.add((matrix.indices[lo:hi].tobytes(), matrix.data[lo:hi].tobytes()))
        if len(distinct) >= k:
            break
    k = min(k, len(distinct))
    with threadpool_limits(limits=1):
        if len(ids) <= 512:
            model = KMeans(n_clusters=k, random_state=42, n_init=10)
        else:
            model = MiniBatchKMeans(
                n_clusters=k,
                random_state=42,
                n_init=3,
                batch_size=min(1024, len(ids)),
                reassignment_ratio=0,
            )
        labels = model.fit_predict(matrix)
        background = np.asarray(matrix.mean(axis=0)).ravel()
    centers = np.asarray(model.cluster_centers_, dtype="<f4")
    c.executemany("UPDATE docs SET cluster=? WHERE id=?", ((int(l), pid) for l, pid in zip(labels, ids)))
    for i, center in enumerate(centers):
        delta = center - background
        weights = delta if k > 1 and np.any(delta > 1e-6) else center
        terms = [names[n] for n in weights.argsort()[::-1][:10] if weights[n] > 1e-6]
        c.execute("INSERT INTO cluster_terms VALUES(?,?)", (i, json.dumps(terms, ensure_ascii=False)))
    # Numeric arrays and JSON only. Never load a pickled model from a workspace.
    c.execute(
        "INSERT INTO topic_model VALUES(1,?,?,?,?,?,?,?,?)",
        (
            job,
            utc_now(),
            requested,
            base,
            k,
            json.dumps(names, ensure_ascii=False),
            idf.tobytes(),
            centers.tobytes(),
        ),
    )
    return len(ids)


def assign(c):
    """Keep the vocabulary, IDF and centroids fixed until the next fit."""
    import numpy as np

    ids = [r[0] for r in c.execute("SELECT id FROM topic_dirty ORDER BY id")]
    if not ids:
        return 0
    row = c.execute("SELECT terms,idf,centers,k FROM topic_model").fetchone()
    if not row:
        return 0
    names = json.loads(row[0])
    idf = np.frombuffer(row[1], dtype="<f4")
    centers = np.frombuffer(row[2], dtype="<f4").reshape(row[3], len(names))
    if len(idf) != len(names) or not np.isfinite(centers).all() or not np.isfinite(idf).all():
        raise ValueError("聚类参数异常，请重新聚类")
    norms = np.sum(centers * centers, axis=1)
    assigned = 0
    for offset in range(0, len(ids), 256):
        batch = ids[offset : offset + 256]
        matrix, _ = _matrix(c, batch, names, idf)
        # Squared Euclidean distance to the frozen centers, dropping the constant ||x||².
        scores = matrix @ centers.T
        labels = (norms - 2 * scores).argmin(axis=1)
        updates = []
        for i, pid in enumerate(batch):
            label = int(labels[i]) if scores[i, labels[i]] > 0 else None
            assigned += int(label is not None)
            updates.append((label, pid))
        c.executemany("UPDATE docs SET cluster=? WHERE id=?", updates)
    c.execute("DELETE FROM topic_dirty")
    return assigned
