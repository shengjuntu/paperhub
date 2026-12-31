"""Topic membership uses the same keep/skip decision as the discovery radar."""

import json

from litreview_runtime.db import utc_now

from paperhub.discovery.store import enqueue_in


class Missing(Exception):
    pass


class Conflict(Exception):
    pass


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def one(c, sql, args, message):
    row = c.execute(sql, args).fetchone()
    if row is None:
        raise Missing(message)
    return row


def init(db):
    with db.connect() as c:
        c.executescript("""
          CREATE TABLE IF NOT EXISTS review_scope(topic INTEGER PRIMARY KEY,question TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS review_history(id INTEGER PRIMARY KEY,topic INTEGER,paper INTEGER,
            choice TEXT,reason TEXT,origin TEXT,created TEXT);
          CREATE INDEX IF NOT EXISTS review_history_paper ON review_history(topic,paper,id);
          CREATE TABLE IF NOT EXISTS review_evidence(id INTEGER PRIMARY KEY,topic INTEGER,paper INTEGER,
            fingerprint TEXT NOT NULL,record TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,
            UNIQUE(topic,paper,fingerprint));
          CREATE INDEX IF NOT EXISTS review_evidence_topic ON review_evidence(topic,active,paper);
          CREATE TABLE IF NOT EXISTS review_versions(id INTEGER PRIMARY KEY,topic INTEGER,num INTEGER,
            request_key TEXT,input TEXT NOT NULL,job INTEGER UNIQUE,body TEXT,generated TEXT,published TEXT,created TEXT,
            UNIQUE(topic,num),UNIQUE(topic,request_key));
          INSERT INTO review_history(topic,paper,choice,reason,origin,created)
          SELECT f.topic,f.paper_id,f.choice,'','雷达',f.updated FROM radar_feedback f
          WHERE NOT EXISTS (SELECT 1 FROM review_history h WHERE h.topic=f.topic AND h.paper=f.paper_id);
        """)


def topic(c, tid):
    return one(c, "SELECT * FROM radar_topics WHERE id=?", (tid,), "研究专题不存在")


def decide(c, tid, pid, choice, reason, origin):
    topic(c, tid)
    one(c, "SELECT id FROM papers WHERE id=?", (pid,), "论文不存在")
    now = utc_now()
    last = c.execute(
        "SELECT choice,reason,origin FROM review_history WHERE topic=? AND paper=? ORDER BY id DESC LIMIT 1",
        (tid, pid),
    ).fetchone()
    if choice in ("keep", "skip"):
        c.execute(
            "INSERT OR REPLACE INTO radar_feedback VALUES(?,?,?,?)",
            (tid, pid, choice, now),
        )
    else:
        c.execute("DELETE FROM radar_feedback WHERE topic=? AND paper_id=?", (tid, pid))
    if not last or tuple(last) != (choice, reason, origin):
        c.execute(
            "INSERT INTO review_history(topic,paper,choice,reason,origin,created) VALUES(?,?,?,?,?,?)",
            (tid, pid, choice, reason, origin, now),
        )


def selections(c, tid):
    return [
        dict(r)
        for r in c.execute(
            """
      WITH latest AS (SELECT paper,max(id) id FROM review_history WHERE topic=? GROUP BY paper),
      pool AS (SELECT paper FROM latest UNION SELECT paper_id FROM radar_feedback WHERE topic=?)
      SELECT p.id,p.title,p.source,p.source_id,coalesce(f.choice,'pending') choice,
             coalesce(h.reason,'') reason,coalesce(h.origin,'雷达') origin
        FROM pool JOIN papers p ON p.id=pool.paper LEFT JOIN latest l ON l.paper=p.id
        LEFT JOIN review_history h ON h.id=l.id LEFT JOIN radar_feedback f ON f.topic=? AND f.paper_id=p.id
        ORDER BY p.title,p.id""",
            (tid, tid, tid),
        )
    ]


def evidence(c, tid, active_only=True):
    cond = "AND active=1" if active_only else ""
    return [
        {"id": r["id"], **json.loads(r["record"])}
        for r in c.execute(
            f"SELECT id,record FROM review_evidence WHERE topic=? {cond} ORDER BY id",
            (tid,),
        )
    ]


def question(c, tid):
    row = c.execute(
        "SELECT question FROM review_scope WHERE topic=?", (tid,)
    ).fetchone()
    return row[0] if row else ""


def version(c, tid, number):
    return one(
        c,
        """SELECT v.*,j.status,j.error_msg FROM review_versions v JOIN jobs j ON j.id=v.job
                     WHERE v.topic=? AND v.num=?""",
        (tid, number),
        "综述版本不存在",
    )


def status(row):
    return {
        "version": row["num"],
        "job": row["job"],
        "status": row["status"],
        "published": row["published"],
        "created": row["created"],
        "error": row["error_msg"],
    }


def editorial_changes(c, tid):
    previous = c.execute(
        """SELECT num,body,generated FROM review_versions WHERE topic=?
        AND published IS NOT NULL ORDER BY num DESC LIMIT 1""",
        (tid,),
    ).fetchone()
    if not previous:
        return None
    raw = json.loads(previous["generated"])
    edited = json.loads(previous["body"])
    return {
        "version": previous["num"],
        "added_claims": [x for x in edited["claims"] if x not in raw["claims"]],
        "removed_claims": [x for x in raw["claims"] if x not in edited["claims"]],
        "added_gaps": [x for x in edited["gaps"] if x not in raw["gaps"]],
        "removed_gaps": [x for x in raw["gaps"] if x not in edited["gaps"]],
    }


def submit(db, tid, request_key, engine, cfg):
    from .generate import model_identity

    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        t = topic(c, tid)
        old = c.execute(
            "SELECT num,job,input FROM review_versions WHERE topic=? AND request_key=?",
            (tid, request_key),
        ).fetchone()
        if old:
            if json.loads(old["input"])["engine"] != engine:
                raise Conflict("同一请求编号已用于其他生成方式")
            return {"version": old["num"], "job": old["job"]}
        q = question(c, tid)
        if not q.strip():
            raise Conflict("先保存本专题要回答的研究问题")
        pool = selections(c, tid)
        papers = {p["id"] for p in pool if p["choice"] == "keep"}
        refs = [e for e in evidence(c, tid) if e["paper_id"] in papers]
        if not refs:
            raise Conflict("至少为一篇已纳入论文保存一条证据")
        num = c.execute(
            "SELECT COALESCE(max(num),0)+1 FROM review_versions WHERE topic=?", (tid,)
        ).fetchone()[0]
        snap = {
            "name": t["name"],
            "question": q,
            "selections": pool,
            "evidence": refs,
            "engine": engine,
            "model": model_identity(cfg) if engine == "llm" else "extractive-v1",
            "format": 1,
            "prompt_revision": "review-map-reduce-v1" if engine == "llm" else None,
            "continuation": editorial_changes(c, tid),
        }
        vid = c.execute(
            "INSERT INTO review_versions(topic,num,request_key,input,created) VALUES(?,?,?,?,?)",
            (tid, num, request_key, dump(snap), utc_now()),
        ).lastrowid
        job = enqueue_in(
            c,
            "review_generate",
            {"version_id": vid, "config_path": cfg["config_path"]},
            tid,
        )
        c.execute("UPDATE review_versions SET job=? WHERE id=?", (job, vid))
        return {"version": num, "job": job}
