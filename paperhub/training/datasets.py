"""Select from immutable candidates and use a common held-out set for comparisons."""

from collections import Counter

from litreview_runtime.db import utc_now

from . import store
from .corpus import normalized


def publish(db, generation, mode, threshold, darwin_job):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        g = store.task(c, generation)
        if (
            g["kind"] not in ("ibt_generate", "legacy_import")
            or g["status"] != "success"
        ):
            raise store.Conflict("请先完成回译或导入训练样本")
        data = store.samples(c, generation)
        ibt = {
            x["chunk"]
            for x in data
            if x["score"] is not None
            and x["score"] >= threshold
            and x["split"] == "train"
        }
        darwin = set()
        if darwin_job:
            d = store.task(c, darwin_job)
            if (
                d["kind"] != "darwin_filter"
                or d["status"] != "success"
                or d["params"]["generation"] != generation
            ):
                raise store.Conflict("Darwin 筛选与本次候选不匹配")
            darwin = set(d["result"]["survivors"])
        if mode == "legacy" and g["kind"] != "legacy_import":
            raise store.Conflict("请先登记并导入训练样本")
        if mode not in ("ibt", "legacy") and not darwin_job:
            raise store.Conflict("先选择该批次的 Darwin 结果")
        selected = {
            "legacy": {x["chunk"] for x in data if x["split"] == "train"},
            "ibt": ibt,
            "darwin": darwin,
            "intersection": ibt & darwin,
            "union": ibt | darwin,
        }[mode]
        # Reserve held-out questions/answers before selecting training rows. This also
        # removes exact duplicate instructions across papers even when identities differ.
        qs = set()
        answers = set()
        members = []
        duplicates = []
        for split in ("test", "validation", "train"):
            for x in data:
                if x["split"] != split:
                    continue
                if split == "train" and x["chunk"] not in selected:
                    continue
                if (
                    split != "train"
                    and mode != "legacy"
                    and (x["score"] is None or x["score"] < threshold)
                ):
                    continue
                q, a = normalized(x["instruction"]), normalized(x["output"])
                if q in qs or a in answers:
                    duplicates.append(x["chunk"])
                    continue
                qs.add(q)
                answers.add(a)
                members.append(
                    {"chunk": x["chunk"], "split": split, "group": x["group_id"]}
                )
        counts = dict(Counter(x["split"] for x in members))
        if not counts.get("train"):
            raise store.Conflict("当前筛选未留下训练样本，可检查分数、重复项和来源分组")
        selection = {
            "mode": mode,
            "threshold": threshold,
            "darwin_job": darwin_job,
            "generation": generation,
        }
        manifest = {
            "members": members,
            "counts": counts,
            "dedup_excluded": duplicates,
            "training_pool": {
                "ibt": len(ibt),
                "darwin": len(darwin),
                "intersection": len(ibt & darwin),
            },
            "generation": generation,
            "split_policy": "paper family; reserved heldout first",
        }
        key = store.digest(store.dump([selection, manifest]))
        c.execute(
            "INSERT OR IGNORE INTO train_datasets(batch,generation,selection,manifest,created,version_key) VALUES(?,?,?,?,?,?)",
            (
                g["batch"],
                generation,
                store.dump(selection),
                store.dump(manifest),
                utc_now(),
                key,
            ),
        )
        return c.execute(
            "SELECT id FROM train_datasets WHERE version_key=?", (key,)
        ).fetchone()[0]
