"""Freeze source passages and assign transitive paper families before any model sees them."""

import json
import re
import unicodedata
from collections import defaultdict
from contextlib import closing
from itertools import chain

from litreview_runtime.db import utc_now

from paperhub.storage import readonly
from paperhub.reviews import evidence
from paperhub.reviews.store import Conflict, Missing, dump

from . import store
from .ibt_text import PAGE_RE, REF_RE, clean_line, is_noise_line


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def pieces(text, budget=1100):
    # Preserve source offsets while cleaning the training answer separately.
    start = None
    end = 0
    chars = 0
    lines = []
    cursor = 0
    boundaries = (
        m.end()
        for m in re.finditer(r"\r\n|[\r\n]|(?<=[。！？])|(?<=[.!?])(?=[ \t])", text)
    )
    for stop in chain(boundaries, [len(text)]):
        beginning, cursor = cursor, stop
        raw = text[beginning:stop]
        line = clean_line(raw)
        if REF_RE.fullmatch(line.rstrip(":").strip()):
            break
        if not line or PAGE_RE.fullmatch(line) or is_noise_line(line):
            continue
        if lines and chars + len(line) > budget:
            if chars >= 60:
                yield start, end, " ".join(lines)
            lines = []
            chars = 0
            start = None
        if len(line) > budget * 2:
            # Preserve the original location even for unpunctuated OCR text.
            for i in range(0, len(raw), budget):
                span = raw[i : i + budget]
                answer = clean_line(span)
                if len(answer) >= 60:
                    yield beginning + i, beginning + i + len(span), answer
            continue
        if start is None:
            start = beginning
        end = stop
        chars += len(line)
        lines.append(line)
    if lines and chars >= 60:
        yield start, end, " ".join(lines)


def families(docs, seed, valid_percent, test_percent):
    parent = {p["id"]: p["id"] for p in docs}

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen = {}
    for p in docs:
        for key in p["keys"]:
            prior = seen.setdefault(key, p["id"])
            parent[root(p["id"])] = root(prior)
    groups = defaultdict(list)
    for p in docs:
        groups[root(p["id"])].append(p)
    identifiers = {
        i: store.digest(dump(sorted({k for p in ps for k in p["keys"]})))
        for i, ps in groups.items()
    }
    # Empty/unreadable documents have no samples and must not consume a usable holdout slot.
    ordered = sorted(
        (i for i in groups if any(p["chunks"] for p in groups[i])),
        key=lambda i: store.digest(str(seed) + identifiers[i]),
    )
    n = len(ordered)
    nt = min(
        max(0, n - 1),
        max(int(test_percent > 0 and n >= 2), round(n * test_percent / 100)),
    )
    nv = min(
        max(0, n - nt - 1),
        max(int(valid_percent > 0 and n - nt >= 2), round(n * valid_percent / 100)),
    )
    test = set(ordered[:nt])
    valid = set(ordered[nt : nt + nv])
    for p in docs:
        gid = root(p["id"])
        p.update(
            group=identifiers[gid],
            split="test" if gid in test else "validation" if gid in valid else "train",
        )


def select(db, r):
    with db.connect() as c:
        if r.source == "topic":
            if not c.execute(
                "SELECT 1 FROM radar_topics WHERE id=?", (r.topic,)
            ).fetchone():
                raise Missing("专题不存在")
            ids = [
                x[0]
                for x in c.execute(
                    "SELECT paper_id FROM radar_feedback WHERE topic=? AND choice='keep' ORDER BY paper_id LIMIT ?",
                    (r.topic, r.limit),
                )
            ]
            return ids, {"topic": r.topic}
        if r.source in ("cluster", "fulltext"):
            e = c.execute(
                "SELECT e.job,e.path FROM search_active a JOIN search_editions e ON e.job=a.job"
            ).fetchone()
            if not e:
                raise Conflict("请先构建工作区聚类索引")
            if r.source == "fulltext":
                from paperhub.discovery.index import search_file

                result = search_file(
                    e["path"], r.query.strip(), page=1, page_size=r.limit
                )
                return [p["paper_id"] for p in result["results"]], {
                    "edition": e["job"],
                    "query": r.query.strip(),
                    "total": result["total"],
                }
            with closing(readonly(e["path"])) as ro:
                ids = [
                    x[0]
                    for x in ro.execute(
                        "SELECT id FROM docs WHERE cluster=? ORDER BY id LIMIT ?",
                        (r.cluster, r.limit),
                    )
                ]
            return ids, {"edition": e["job"], "cluster": r.cluster}
    if r.source == "search":
        return [x["id"] for x in db.search_papers(r.query.strip(), limit=r.limit)], {
            "query": r.query.strip()
        }
    return sorted(set(r.paper_ids))[: r.limit], {}


def load_doc(db, cfg, pid, cap):
    with db.connect() as c:
        p = dict(
            store.one(
                c,
                "SELECT id,title,source,source_id,version,doi,html_url FROM papers WHERE id=?",
                (pid,),
                "论文不存在",
            )
        )
        hashes = [
            x[0]
            for x in c.execute(
                "SELECT sha256 FROM paper_files WHERE paper_id=? AND sha256 IS NOT NULL",
                (pid,),
            )
            if x[0]
        ]
    keys = {"paper:" + str(pid)}
    if p["source"] == "arxiv":
        keys.add("arxiv:" + re.sub(r"v\d+$", "", normalized(p["source_id"])))
    if p["doi"]:
        keys.add(
            "doi:"
            + re.sub(r"^(https?://(dx\.)?doi.org/|doi:\s*)", "", normalized(p["doi"]))
        )
    title = normalized(p["title"])
    if len(title) >= 15:
        keys.add("title:" + title)
    for value in (p["source_id"], p["html_url"] or "", p["doi"] or ""):
        match = re.search(
            r"(?:arxiv[.:/a-z]*|^)(\d{4}\.\d{4,5})(?:v\d+)?(?:$|[?#/])",
            value,
            re.IGNORECASE,
        )
        if match:
            keys.add("arxiv:" + match[1])
    keys.update("sha:" + h for h in hashes)
    locs = evidence.sources(db, cfg, pid, with_text=True)
    paged = [s for s in locs if s["kind"] in ("page", "text")]
    abstracts = [s for s in locs if s["kind"] == "abstract"]
    chunks = []
    seen = set()
    archives = {}
    for group in (paged, abstracts):
        for loc in group:
            src = dict(loc)
            body = src.pop("text")
            if len(body) > 100:
                keys.add("source-text:" + store.digest(normalized(body)))
            if src.get("sha256"):
                keys.add("sha:" + src["sha256"])
            for start, end, answer in pieces(body):
                norm = normalized(answer)
                if norm in seen:
                    continue
                seen.add(norm)
                if src["kind"] == "page" and "archived_pdf" not in src:
                    cache = (
                        src["file_id"],
                        src.get("sha256") or (src["run"], src["page"]),
                    )
                    if cache not in archives:
                        archives[cache] = evidence.archive_pdf(db, src, body)
                    src["archived_pdf"] = archives[cache]
                chunks.append(
                    (dict(src, start=start, end=end), body[start:end], answer)
                )
                if len(chunks) >= cap:
                    break
            if len(chunks) >= cap:
                break
        if chunks:
            break
    return {**p, "keys": sorted(keys), "chunks": chunks}


def freeze(db, cfg, r):
    key = str(r.request_key)
    params = r.model_dump(mode="json", exclude={"request_key"})

    def existing(c):
        old = c.execute(
            "SELECT id,input FROM train_batches WHERE request_key=?", (key,)
        ).fetchone()
        if old and json.loads(old["input"])["request"] != params:
            raise Conflict("请求编号已被使用")
        return old[0] if old else None

    with db.connect() as c:
        old = existing(c)
        if old:
            return old
    ids, selector = select(db, r)
    if not ids:
        raise Conflict("未选中论文")
    docs = [load_doc(db, cfg, pid, r.chunks_per_paper) for pid in ids]
    if not any(d["chunks"] for d in docs):
        raise Conflict("所选论文没有足够的可用原文，请先解析或补充摘要")
    families(docs, r.seed, r.validation_percent, r.test_percent)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        old = existing(c)
        if old:
            return old
        bid = c.execute(
            "INSERT INTO train_batches(name,request_key,input,created) VALUES(?,?,?,?)",
            (
                r.name,
                key,
                dump(
                    {
                        "request": params,
                        "selector": selector,
                        "split_policy": "family-v1",
                        "cleaner": "ibt-passage-v1",
                    }
                ),
                utc_now(),
            ),
        ).lastrowid
        for d in docs:
            chunks = d.pop("chunks")
            c.execute(
                "INSERT INTO train_docs VALUES(?,?,?,?,?)",
                (bid, d["id"], d["group"], d["split"], dump(d)),
            )
            c.executemany(
                "INSERT INTO train_chunks(batch,paper,location,raw,answer) VALUES(?,?,?,?,?)",
                ((bid, d["id"], dump(s), raw, a) for s, raw, a in chunks),
            )
        return bid
