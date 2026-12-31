"""Read, compare and export review versions without consulting mutable paper records."""

import hashlib
import json

from . import store


def read(row):
    body = json.loads(row["body"]) if row["body"] else None
    return {
        **store.status(row),
        "input": json.loads(row["input"]),
        "body": body,
        "etag": hashlib.sha256(row["body"].encode()).hexdigest()
        if body is not None
        else None,
    }


def diff(before, after):
    def ids(v):
        return {p["id"]: p for p in v["input"]["selections"] if p["choice"] == "keep"}

    a, b = ids(before), ids(after)
    ea = {e["id"] for e in before["input"]["evidence"]}
    eb = {e["id"] for e in after["input"]["evidence"]}
    old, new = before["body"], after["body"]
    if old is None or new is None:
        raise store.Conflict("两个版本都需要已有草稿")
    # Pair revisions only if the same claim text or the same source ids survive.
    # Unrelated or ambiguous replacements remain distinct additions/removals.
    remaining = list(old["claims"])
    unmatched = []
    for item in new["claims"]:
        if item in remaining:
            remaining.remove(item)
        else:
            unmatched.append(item)

    def refset(item):
        return {r["id"] for r in item["supports"]}

    def matches(x, y):
        return x["text"] == y["text"] or refset(x) == refset(y)

    changed, added = [], []
    for item in unmatched:
        candidates = [r for r in remaining if matches(r, item)]
        if (
            len(candidates) == 1
            and sum(matches(candidates[0], x) for x in unmatched) == 1
        ):
            prior = candidates[0]
            remaining.remove(prior)
            changed.append({"before": prior, "after": item})
        else:
            added.append(item)
    return {
        "from": before["version"],
        "to": after["version"],
        "paper_added": [b[i] for i in sorted(b.keys() - a)],
        "paper_removed": [a[i] for i in sorted(a.keys() - b)],
        "evidence_added": sorted(eb - ea),
        "evidence_removed": sorted(ea - eb),
        "claim_added": added,
        "claim_removed": remaining,
        "claim_changed": changed,
        "gap_added": sorted(set(new["gaps"]) - set(old["gaps"])),
        "gap_removed": sorted(set(old["gaps"]) - set(new["gaps"])),
        "question_change": [before["input"]["question"], after["input"]["question"]]
        if before["input"]["question"] != after["input"]["question"]
        else [],
    }


def markdown(version):
    snap, body = version["input"], version["body"]
    if body is None:
        raise store.Conflict("草稿尚未生成")
    lines = [
        f"# {snap['name']} · v{version['version']}",
        "",
        snap["question"],
        "",
        ("已发布" if version["published"] else "草稿")
        + " · "
        + ("原文与读者笔记" if snap["engine"] == "extractive" else "证据 MapReduce"),
        "",
        "## 结论与引文",
        "",
    ]
    for claim in body["claims"]:
        refs = " ".join(f"[E{r['id']}](#e{r['id']})" for r in claim["supports"])
        lines.extend([f"- {claim['text']} {refs}", ""])
    lines.extend(
        ["## 待核查", "", *["- " + s for s in body["gaps"]], "", "## 引用原文", ""]
    )
    for e in snap["evidence"]:
        p = e["paper"]
        lines.extend(
            [
                f'<a id="e{e["id"]}"></a>',
                f"### E{e['id']} · {p['title']}",
                "",
                f"{p['source']} · {p['source_id']} · {e['source']['label']}",
                "",
                *["> " + line for line in e["quote"].splitlines()],
                "",
            ]
        )
        if e["pdf_sha256"]:
            lines.extend(["PDF SHA-256 `" + e["pdf_sha256"] + "`", ""])
    return "\n".join(lines)


def jsonl(v):
    snap = v["input"]
    rows = [
        {
            "type": "version",
            **{k: val for k, val in v.items() if k not in ("input", "body", "etag")},
            **{
                k: val for k, val in snap.items() if k not in ("selections", "evidence")
            },
        }
    ]
    rows.extend({"type": "selection", **p} for p in snap["selections"])
    rows.extend({"type": "evidence", **e} for e in snap["evidence"])
    if v["body"] is None:
        raise store.Conflict("草稿尚未生成")
    rows.extend({"type": "claim", **c} for c in v["body"]["claims"])
    rows.extend({"type": "gap", "text": s} for s in v["body"]["gaps"])
    return "\n".join(store.dump(r) for r in rows) + "\n"
