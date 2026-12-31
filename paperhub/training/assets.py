"""Historical artifacts retain original provenance; missing reports are never sample rows."""

import hashlib
import json
import re
from pathlib import Path

from litreview_runtime.db import utc_now


from . import store
from .corpus import families


def available(r):
    p = Path(r["path"])
    if r["kind"] in ("adapter", "merged"):
        return (
            p.is_dir()
            and (p / ("adapter_config.json" if r["kind"] == "adapter" else "config.json")).is_file()
            and any(
                x.is_file()
                for pat in (
                    ("adapter_model*.safetensors", "adapter_model.bin")
                    if r["kind"] == "adapter"
                    else ("model*.safetensors", "pytorch_model*.bin")
                )
                for x in p.glob(pat)
            )
        )
    return p.is_file()


def catalog(db):
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM train_assets ORDER BY id")]
    for r in rows:
        r["available"] = available(r)
        if r["available"] and r["kind"] in ("survivors", "ibt"):
            with Path(r["path"]).open("rb") as f:
                r["rows"] = sum(bool(s.strip()) for s in f)
        if r["available"] and r["kind"] in ("memory", "cloud_record"):
            try:
                data = json.loads(Path(r["path"]).read_text(encoding="utf-8-sig"))
                if r["kind"] == "memory":
                    r["entries"] = len(data.get("entries") or [])
                else:
                    info = data.get("output") or data.get("job") or {}
                    r["snapshot_status"] = info.get("status")
                    r["remote_id"] = info.get("job_id")
            except (ValueError, OSError, AttributeError) as exc:
                r["read_error"] = str(exc)
    return rows


def import_rows(db, asset, key, seed=7):
    with db.connect() as c:
        a = dict(store.one(c, "SELECT * FROM train_assets WHERE id=?", (asset,), "资产不存在"))
    if a["kind"] not in ("survivors", "ibt") or not available(a):
        raise store.Conflict("需要可用的问答 JSONL")
    raw = Path(a["path"]).read_bytes()
    stamp = hashlib.sha256(raw).hexdigest()
    docs = {}
    dropped = 0
    lines = raw.decode("utf-8-sig").splitlines()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        r = json.loads(line)
        name = str(r.get("filename") or "").strip()
        old = r.get("docid")
        q, answer = r.get("instruction"), r.get("output")
        if (old in (None, "") and not name) or not all(isinstance(s, str) and s.strip() for s in (q, answer)):
            dropped += 1
            continue
        doc = str(old) if old not in (None, "") else name
        d = docs.setdefault(
            doc,
            {
                "id": -len(docs) - 1,
                "title": name or "样本 #" + doc,
                "keys": ["doc:" + doc],
                "chunks": [],
            },
        )
        if name:
            d["keys"].append("file:" + name.casefold())
        arxiv = re.search(r"(\d{4}\.\d{4,5})(?:v\d+)?", name)
        if arxiv:
            d["keys"].append("arxiv:" + arxiv[1])
        d["chunks"].append((n, r))
    if not docs:
        raise store.Conflict("文件可登记，但没有可据以分组的 docid 或文件名，不能生成隔离的数据集")
    families(list(docs.values()), seed, 10, 10)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        old = c.execute("SELECT id FROM train_tasks WHERE request_key=?", (key,)).fetchone()
        if old:
            t = store.task(c, old[0])
            if t["params"] != {"asset": asset, "sha256": stamp} or t["kind"] != "legacy_import":
                raise store.Conflict("请求编号已被使用")
            return t["id"]
        previous = c.execute(
            """SELECT t.id FROM train_tasks t JOIN jobs j ON j.id=t.id WHERE j.kind='legacy_import'
             AND json_extract(params,'$.asset')=? AND json_extract(params,'$.sha256')=?""",
            (asset, stamp),
        ).fetchone()
        if previous:
            return previous[0]
        bid = c.execute(
            "INSERT INTO train_batches(name,input,created) VALUES(?,?,?)",
            (
                a["label"],
                store.dump(
                    {
                        "asset": asset,
                        "sha256": stamp,
                        "seed": seed,
                        "split_policy": "legacy-document-family-v1",
                    }
                ),
                utc_now(),
            ),
        ).lastrowid
        jid = store.queue(c, "legacy_import", bid, None, key, {"asset": asset, "sha256": stamp})
        count = 0
        for d in docs.values():
            pairs = d.pop("chunks")
            c.execute(
                "INSERT INTO train_docs VALUES(?,?,?,?,?)",
                (bid, d["id"], d["group"], d["split"], store.dump(d)),
            )
            for n, r in pairs:
                info = {
                    "kind": "legacy_qa",
                    "label": "导入问答 · 原页未核验",
                    "asset": asset,
                    "line": n,
                    "file_sha256": stamp,
                    "docid": r.get("docid"),
                    "filename": r.get("filename"),
                    "cluster": r.get("cluster"),
                    "uses": r.get("uses"),
                    "energy": r.get("energy"),
                }
                ch = c.execute(
                    "INSERT INTO train_chunks(batch,paper,location,raw,answer) VALUES(?,?,?,?,?)",
                    (bid, d["id"], store.dump(info), r["output"], r["output"]),
                ).lastrowid
                score = r.get("score")
                if type(score) is not int or not 1 <= score <= 5:
                    score = None
                c.execute(
                    "INSERT INTO train_samples VALUES(?,?,?,?,?)",
                    (
                        jid,
                        ch,
                        r["instruction"],
                        score,
                        r.get("reasoning") or "样本记录",
                    ),
                )
                count += 1
        result = {"imported": count, "unattributed": dropped, "sha256": stamp}
        c.execute("UPDATE train_tasks SET result=? WHERE id=?", (store.dump(result), jid))
        c.execute(
            "UPDATE jobs SET status='success',progress=1,finished_at=? WHERE id=?",
            (utc_now(), jid),
        )
        return jid
