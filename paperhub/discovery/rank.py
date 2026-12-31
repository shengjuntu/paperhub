"""Rank the same acquisition window with topic keywords and explicit interest seeds."""

import json
from collections import defaultdict
from datetime import date, datetime, timezone

import numpy as np

from paperhub.plugins.tokenizer import tokenize

from . import features, store


def make_doc(row, fallback=""):
    title = row["title"] or ""
    abstract = (row["abstract"] or "").strip()
    body = abstract or fallback
    text = (title + "\n" + body).strip()[:6000]
    return {
        "id": row["id"],
        "title": title,
        "text": text,
        "basis": "摘要" if abstract else "解析页" if fallback else "标题",
        "excerpt": (body or title)[:360],
        "digest": features.digest(text),
    }


def seeds(c, topic):
    linked = {}
    virtual = []

    def add(pid, origin, when=None):
        entry = linked.setdefault(pid, {"origins": set(), "added": None})
        entry["origins"].add(origin)
        if when and (not entry["added"] or when > entry["added"]):
            entry["added"] = when

    for pid in topic["paper_ids"]:
        add(pid, "指定论文")
    for scope in topic["scopes"]:
        for r in c.execute("SELECT paper_id,date_added FROM zotero_seeds WHERE scope=?", (scope,)):
            add(r[0], scope, r[1])
    for mark in topic["marks"]:
        for r in c.execute("SELECT paper_id,created_at FROM paper_marks WHERE label=?", (mark,)):
            add(r[0], mark, r[1])
    if topic["core_topic"]:
        for r in c.execute(
            "SELECT * FROM core_papers WHERE active=1 AND topic=? ORDER BY id", (topic["core_topic"],)
        ):
            match = c.execute(
                "SELECT id FROM papers WHERE source=? AND source_id=?", (r["source"], r["source_id"])
            ).fetchone()
            if not match and r["doi"]:
                exact = c.execute(
                    "SELECT id FROM papers WHERE doi=? COLLATE NOCASE LIMIT 2", (r["doi"],)
                ).fetchall()
                if len(exact) == 1:
                    match = exact[0]
            if match:
                add(match[0], "核心书目", r["created_at"])
            else:
                d = make_doc({"id": -r["id"], "title": r["title"], "abstract": ""})
                virtual.append({**d, "origins": ["核心书目"], "added": r["created_at"]})
    out = []
    for pid, src in sorted(linked.items()):
        r = c.execute("SELECT id,title,abstract FROM papers WHERE id=?", (pid,)).fetchone()
        if not r:
            continue
        from .pages import current_pages

        texts = [] if r["abstract"] else current_pages(c, pid, limit=1)[1]
        d = make_doc(r, texts[0]["text"][:5500] if texts else "")
        out.append({**d, **src, "origins": sorted(src["origins"])})
    return out + virtual


def candidates(c, window):
    """Discovery dates follow local arrivals and source changes, separate from publication dates."""
    first, last = window["first"], window["last"]
    batch = window.get("job_id")
    events = defaultdict(list)
    if batch is not None:
        j = c.execute(
            """SELECT 1 FROM harvest_runs h JOIN jobs j ON j.id=h.id WHERE h.id=?
             AND j.kind IN ('collect_arxiv','collect_conference') AND h.enumerated=1""",
            (batch,),
        ).fetchone()
        if not j:
            raise ValueError("此采集批次不存在或尚未完整列举会议/arXiv 题录")
    condition = (
        "j.id=?"
        if batch
        else "substr(COALESCE(i.recorded_at,j.finished_at,j.started_at,j.created_at),1,10) BETWEEN ? AND ? AND i.action IN ('updated','inserted')"
    )
    args = (batch,) if batch else (first, last)
    for r in c.execute(
        f"""SELECT i.paper_id,j.input_json AS params,i.payload,COALESCE(i.recorded_at,j.finished_at,j.started_at,j.created_at) arrival,j.id
          FROM harvest_items i JOIN jobs j ON i.job=j.id JOIN harvest_runs h ON j.id=h.id
          WHERE h.enumerated=1 AND i.paper_id IS NOT NULL AND j.kind IN ('collect_arxiv','collect_conference')
          AND {condition} ORDER BY j.id""",
        args,
    ):
        p = json.loads(r["params"])
        e = {"source": p["source"], "job": r["id"], "date": r["arrival"][:10]}
        if p["source"] == "conference":
            raw = json.loads(r["payload"])
            e.update(venue=p["venue"], year=p["year"], session=(raw.get("extra") or {}).get("session") or "")
        events[r["paper_id"]].append(e)
    # Include pre-v0.3 records in their original local arrival window.
    if batch is None:
        for r in c.execute(
            """SELECT id,source,created_at FROM papers WHERE source IN ('arxiv','confgrab')
             AND substr(created_at,1,10) BETWEEN ? AND ? AND NOT EXISTS
             (SELECT 1 FROM harvest_refs h WHERE h.paper_id=papers.id AND h.origin LIKE 'zotero:%')
             """,
            (first, last),
        ):
            if r["id"] not in events:
                events[r["id"]].append(
                    {
                        "source": "arxiv" if r["source"] == "arxiv" else "conference",
                        "date": r["created_at"][:10],
                        "job": None,
                    }
                )
    results = []
    ids = sorted(events)
    for i in range(0, len(ids), 400):
        chunk = ids[i : i + 400]
        for r in c.execute(
            "SELECT * FROM papers WHERE id IN (" + ",".join("?" for _ in chunk) + ") ORDER BY id", chunk
        ):
            ev = events[r["id"]]
            labels = []
            for e in ev:
                if e.get("year"):
                    kind = "历史会议补采" if e["year"] < int(e["date"][:4]) else "会议收录"
                    label = f"{e['venue'].upper()} {e['year']} · {kind}"
                    if r["source"] == "arxiv":
                        label += " · 有 arXiv 版本"
                elif e["source"] == "arxiv":
                    published = (r["published_at"] or "")[:10]
                    if not published:
                        label = "arXiv · 发表日期未知"
                    elif published < first:
                        label = "arXiv · 历史论文入库或更新"
                    else:
                        label = "arXiv · 窗口内提交" if published <= last else "arXiv"
                else:
                    label = "会议题录"
                if label not in labels:
                    labels.append(label)
            metadata = " ".join(
                [
                    r["primary_category"] or "",
                    r["categories_json"] or "",
                    *(str(e.get("session", "")) + " " + str(e.get("venue", "")) for e in ev),
                ]
            )
            results.append(
                {
                    **make_doc(r),
                    "events": ev,
                    "labels": labels,
                    "published": r["published_at"],
                    "metadata": metadata,
                }
            )
    return results


def freshness(added, asof):
    if not added:
        return 1.0
    try:
        age = max(0, (asof - date.fromisoformat(added[:10])).days)
    except ValueError:
        return 1.0
    return 0.5 + 0.5 * 2 ** (-age / 365.0)


def publish(db, jid, params):
    topic = params["topic"]
    with db.connect() as c:
        c.execute("BEGIN")
        seed = seeds(c, topic)
        pool = candidates(c, params)
    excluded = {r["id"] for r in seed}
    docs = [d for d in pool if d["id"] not in excluded]
    query = set(tokenize(topic["keywords"] or topic["name"]))
    weight_date = datetime.now(timezone.utc).date()
    weights = np.array([freshness(s["added"], weight_date) for s in seed])
    model = "keyword-coverage-v1"
    misses = 0
    matrix = None
    if docs and seed:
        matrix, model, misses = features.matrix(db, [d["text"] for d in docs + seed])
    results = []
    for start in range(0, len(docs), 96):
        scores = None
        if matrix is not None:
            scores = matrix[start : min(start + 96, len(docs))] @ matrix[len(docs) :].T
            if hasattr(scores, "toarray"):
                scores = scores.toarray()
        for i, d in enumerate(docs[start : start + 96]):
            terms = set(tokenize(d["text"] + " " + d["metadata"]))
            matches = sorted(terms & query)
            base = len(matches) / max(1, len(query))
            neighbors = []
            if scores is not None:
                similarity = np.maximum(0, scores[i]).clip(0, 1)
                weighted = similarity * weights
                for pos in np.argsort(-weighted, kind="stable")[:3]:
                    if weighted[pos] <= 0:
                        break
                    s = seed[pos]
                    neighbors.append(
                        dict(
                            paper_id=s["id"],
                            title=s["title"],
                            basis=s["basis"],
                            origins=s["origins"],
                            excerpt=s["excerpt"],
                            digest=s["digest"],
                            cosine=float(similarity[pos]),
                            weight=float(weights[pos]),
                            contribution=float(weighted[pos]),
                            overlap=sorted(terms & set(tokenize(s["text"])))[:12],
                        )
                    )
            score = (
                (0.85 * neighbors[0]["contribution"] + 0.15 * base)
                if neighbors
                else (0.15 * base if seed else base)
            )
            info = {k: d[k] for k in ("title", "basis", "digest", "excerpt", "labels", "events", "published")}
            info.update(matched=matches, neighbors=neighbors)
            results.append((jid, d["id"], score, base, json.dumps(info, ensure_ascii=False)))
    summary = {
        "candidates": len(pool),
        "excluded_seeds": len(pool) - len(docs),
        "ranked": len(docs),
        "seeds": len(seed),
        "model": model,
        "new_features": misses,
    }
    snapshot = {
        "topic": topic,
        "first": params["first"],
        "last": params["last"],
        "job_id": params.get("job_id"),
        "weight_date": weight_date.isoformat(),
        "algorithm": "max-weighted-cosine-85-keywords-15-v1",
        "seeds": [{k: v for k, v in s.items() if k != "text"} for s in seed],
    }
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        c.executemany("INSERT INTO radar_hits VALUES(?,?,?,?,?)", results)
        store.finish(c, jid, summary, snapshot)
