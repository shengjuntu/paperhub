"""Exercise actual PDF collection, parsing, search and clustering with synthetic data."""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import fitz

from litreview_runtime.db import LitReviewDB
from paperhub.discovery import index, store
from paperhub.harvest import store as harvest, worker
from paperhub.vault import catalog

TOPICS = (
    "acoustic speech phoneme",
    "satellite ocean mapping",
    "supply trade logistics",
    "vision pixels segmentation",
    "astronomy telescope stars",
    "market finance equity",
    "forest climate carbon",
    "grammar translation vocabulary",
    "architecture building housing",
    "optics laser spectrum",
)


def create_pdfs(root, start, count, day=0):
    templates = {}
    for i in range(start, start + count):
        group = i % len(TOPICS)
        key = (group, i // 10 % 20)
        if key not in templates:
            with fitz.open() as doc:
                text = TOPICS[group] + f" dataset{key[1]} " + (f"dailybatch{day}" if day else "reference")
                doc.new_page().insert_text((32, 50), text + "\n" + TOPICS[group])
                templates[key] = doc.tobytes()
        target = root / f"folder-{i % 100}" / f"study-{i:06}.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(templates[key] + f"\n% document {i}\n".encode())
        if day:
            os.utime(target, (1000000000, 1000000000))


def collect(db):
    with db.connect() as c:
        params = catalog.params(c.execute("SELECT * FROM vault_sources").fetchone())
        job = harvest.enqueue(c, params)
    start = perf_counter()
    assert worker.run_one(db)
    run = harvest.jobs(db, job)[0]
    assert run["status"] == "success", run
    return dict(
        scan_seconds=round(perf_counter() - start, 3),
        skipped=run["skipped_pdf"],
        read=run.get("checked_pdf"),
    )


def jobs(db):
    start = perf_counter()
    result = []
    for _ in range(6):
        if not store.run_one(db):
            break
        item = next(j for j in store.job_list(db) if j["status"] not in ("running", "pending"))
        assert item["status"] == "success", item
        result.append(json.loads(item["result"]))
    else:
        raise AssertionError("Unexpected jobs")
    return round(perf_counter() - start, 3), result


def prepare(base, n):
    root = base / "Downloads"
    db = LitReviewDB(base / "ws" / "litreview.sqlite3")
    db.init()
    store.init(db)
    with db.connect() as c:
        assert c.execute("SELECT count(*) FROM papers").fetchone()[0] == 0
        catalog.save(c, str(root), auto_index=True)
    create_pdfs(root, 0, n)
    with db.connect():
        print("Initial", collect(db), flush=True)
        elapsed, result = jobs(db)
    print("Initial search", elapsed, str(result)[:800], flush=True)
    assert result[0]["documents"] == n == result[0]["fulltext"]
    assert sum(r["size"] for r in index.clusters(index.edition(db))) == n


def simulate(base, n=20000, additions=5, days=5, lower_on_day=4):
    from contextlib import closing
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from paperhub.server import create_app
    from paperhub.storage import readonly

    db = LitReviewDB(base / "ws" / "litreview.sqlite3")
    app = create_app(db_path_arg=str(db.path))
    c = TestClient(app)
    root = "/v1/discovery"
    state = c.get(root + "/index-state").json()
    assert state["papers"] == state["active"]["docs"] == n
    if state["active"]["legacy"]:
        request = c.post(root + "/index", json={"mode": "incremental", "parse_pending": True})
        assert request.status_code == 202, request.text
        elapsed, built = jobs(db)
        print("Upgrade", elapsed, built, flush=True)
        assert built[0]["parsed"] == 0 and built[0]["documents"] == n
    path = index.edition(db)

    def labels():
        with closing(readonly(path)) as ro:
            return dict(ro.execute("SELECT id,cluster FROM docs"))

    old = labels()
    for day in range(1, days + 1):
        if day == lower_on_day:
            r = c.post(root + "/cluster-policy", json={"threshold_percent": 0.1})
            assert r.status_code == 200, r.text
            if r.json()["job_id"]:
                jobs(db)
                old = labels()
        before = n + (day - 1) * additions
        create_pdfs(base / "Downloads", before, additions, day)
        scan = collect(db)
        assert scan["read"] == additions and scan["skipped"] == before
        with patch.object(index, "tokenize_stream", wraps=index.tokenize_stream) as tokenize:
            cost, result = jobs(db)
        inc = result[0]
        assert tokenize.call_count == inc["parsed"] == inc["indexed"] == inc["assigned"] == additions
        assert inc["inserted"] == inc["examined"] == additions and inc["trained"] == 0
        assert inc["documents"] == inc["fulltext"] == before + additions
        assert index.edition(db) == path
        hits = index.search_file(path, f"dailybatch{day}", page_size=100)
        assert hits["total"] == additions and all(h["cluster"] is not None for h in hits["results"])
        current = labels()
        model = inc["topics"]
        triggered = model["added"] >= model["trigger"]
        if triggered:
            assert len(result) == 2 and result[1]["trained"] == before + additions
            assert result[1]["indexed"] == 0 and result[1]["topics"]["added"] == 0
        else:
            assert len(result) == 1 and all(current[i] == label for i, label in old.items())
        assert len(current) == len(old) + additions
        old = current
        print(
            json.dumps(
                dict(
                    day=day,
                    **scan,
                    process_seconds=cost,
                    tokenized=tokenize.call_count,
                    parsed=inc["parsed"],
                    assigned=inc["assigned"],
                    added=model["added"],
                    threshold=model["trigger"],
                    refit=triggered,
                    hits=hits["total"],
                    papers=len(old),
                )
            ),
            flush=True,
        )
    scan = collect(db)
    assert scan["read"] == 0 and not store.run_one(db)
    with closing(readonly(path)) as ro:
        assert ro.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert not ro.execute("""SELECT 1 FROM (SELECT term,count(*) df FROM postings GROUP BY term
                            EXCEPT SELECT term,df FROM terms) LIMIT 1""").fetchone()
        assert ro.execute("SELECT count(*) FROM docs WHERE cluster IS NOT NULL").fetchone()[0] == len(old)
    print("Unchanged", scan, "no search or cluster job", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20000)
    parser.add_argument("--add", type=int, default=5)
    parser.add_argument("--days", type=int, default=5)
    parser.add_argument("--lower-on-day", type=int, default=4, help="Use 0 to keep the default percentage")
    args = parser.parse_args()
    if min(args.count, args.add, args.days) < 1:
        parser.error("positive counts required")
    with TemporaryDirectory(prefix="paperhub-daily-") as directory:
        base = Path(directory).resolve()
        prepare(base, args.count)
        simulate(base, args.count, args.add, args.days, args.lower_on_day)
