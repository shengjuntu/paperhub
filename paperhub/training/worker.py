"""An independently supervised worker keeps training off the discovery/harvest queue."""

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from litreview_runtime.db import LitReviewDB, utc_now

from paperhub.config import ROOT, load
from paperhub.harvest.worker import workspace_lock

from . import cloud, generate, store


def external(db, t, cfg):
    p = dict(t["params"])
    train_cfg = cfg["paperhub"].get("training", {})
    python = (
        os.getenv("PAPERHUB_TRAIN_PYTHON") or train_cfg.get("python") or sys.executable
    )
    if not Path(python).is_file():
        raise ValueError("训练 Python 不存在，请配置 paperhub.training.python")
    spec = {**p, "kind": t["kind"]}
    with db.connect() as c:
        if t["kind"] == "darwin_filter":
            spec["rows"] = [
                x
                for x in store.samples(c, p["generation"])
                if x["split"] == "train" and x["score"] is not None
            ]
        elif t["kind"] == "lora_train":
            spec["rows"] = store.rows(c, store.dataset(c, t["dataset"]), "train")
        else:
            if p.get("training_job"):
                trained = store.task(c, p["training_job"])
                spec.update(
                    adapter=trained["result"]["adapter"],
                    base_model=trained["params"]["base_model"],
                    expected_base=trained["result"]["base_sha256"],
                    expected_adapter=trained["result"]["adapter_sha256"],
                )
            else:
                asset = store.one(
                    c,
                    "SELECT path FROM train_assets WHERE id=?",
                    (p["asset"],),
                    "模型资产不存在",
                )
                spec["adapter"] = asset[0]
            if t["kind"] == "model_compare":
                spec["rows"] = store.rows(c, store.dataset(c, t["dataset"]), "test")[
                    : p["limit"]
                ]
                if not spec["rows"]:
                    raise ValueError("数据集没有测试样本")
    out = store.task_dir(db, t["id"])
    # Attempts never overwrite a partially written adapter or an earlier log.
    from tempfile import mkdtemp

    attempt = Path(mkdtemp(prefix="attempt-", dir=out))
    path = attempt / "spec.json"
    path.write_text(store.dump(spec), encoding="utf-8")
    log = attempt / "run.log"
    with log.open("wb") as stream:
        proc = subprocess.Popen(
            [str(python), "-m", "paperhub.training.runner", str(path), "--parent-pipe"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1"},
        )
        try:
            import re

            for line in proc.stdout:
                stream.write(line)
                stream.flush()
                progress = re.match(rb"optimizer_step (\d+)/(\d+) ", line)
                if progress:
                    with db.connect() as c:
                        c.execute(
                            "UPDATE jobs SET progress=? WHERE id=?",
                            (int(progress[1]) / int(progress[2]), t["id"]),
                        )
            code = proc.wait()
        finally:
            proc.stdin.close()
            proc.stdout.close()
    if code:
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 2000))
            tail = f.read().decode(errors="replace")
        raise ValueError(tail[-1500:])
    return json.loads((attempt / "result.json").read_text(encoding="utf-8"))


def recover(db):
    with db.connect() as c:
        c.execute("""UPDATE jobs SET status='pending' WHERE id IN (SELECT id FROM train_tasks)
                  AND status='running' AND kind IN ('ibt_generate','bailian_sft')""")
        c.execute(
            """UPDATE jobs SET status='failed',finished_at=?,error_msg='训练进程中断，可从任务详情重试'
            WHERE id IN (SELECT id FROM train_tasks) AND status='running'""",
            (utc_now(),),
        )


def run_one(db):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        r = c.execute(
            """SELECT j.id FROM jobs j JOIN train_tasks t ON t.id=j.id WHERE j.status='pending'
          OR (j.kind='bailian_sft' AND j.status='running' AND json_extract(t.remote,'$.poll_after')<=?)
          ORDER BY j.id LIMIT 1""",
            (time.time(),),
        ).fetchone()
        if not r:
            return False
        jid = r[0]
        c.execute(
            "UPDATE jobs SET status='running',started_at=coalesce(started_at,?),error_msg=NULL WHERE id=?",
            (utc_now(), jid),
        )
        t = store.task(c, jid)
    try:
        if t["kind"] == "ibt_generate":
            data = generate.run(db, t)
        elif t["kind"] == "bailian_sft":
            data = cloud.execute(db, t, load(t["params"]["config_path"]))
            if data is None:
                with db.connect() as c:
                    c.execute(
                        "UPDATE train_tasks SET remote=json_set(remote,'$.poll_after',?) WHERE id=?",
                        (time.time() + 60, jid),
                    )
                return True
        else:
            data = external(db, t, load(t["params"]["config_path"]))
        store.result(db, jid, data)
    except Exception as exc:  # noqa: BLE001 - isolate failure to this persistent job
        with db.connect() as c:
            c.execute(
                "UPDATE jobs SET status='failed',finished_at=?,error_msg=? WHERE id=?",
                (utc_now(), str(exc)[-2500:], jid),
            )
    return True


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--parent-pipe", action="store_true")
    a = p.parse_args()
    if a.parent_pipe:

        def watch():
            os.read(0, 1)
            os._exit(0)

        threading.Thread(target=watch, daemon=True).start()
    db = LitReviewDB(a.db)
    store.init(db)
    while True:
        with workspace_lock(str(db.path) + ".training") as locked:
            if locked:
                recover(db)
                while True:
                    try:
                        if not run_one(db):
                            time.sleep(0.8)
                    except Exception:
                        logging.getLogger(__name__).exception("training worker")
                        time.sleep(2)
        time.sleep(1)


if __name__ == "__main__":
    main()
