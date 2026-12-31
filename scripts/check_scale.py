"""Exercise the core index on synthetic titles and abstracts in an isolated workspace."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from litreview_runtime.db import LitReviewDB, utc_now

from paperhub.discovery import store, index
from paperhub.plugins.timeline import timeline

TOPICS = (
    "acoustic recognition speech",
    "image classification vision",
    "bilingual machine translation",
    "protein molecular prediction",
    "signal processing radio",
    "market trade economics",
    "system routing traffic",
    "text compression data",
    "visual video tracking",
    "climate change weather",
)


def rows(n):
    now = utc_now()
    for i in range(n):
        topic = TOPICS[i % len(TOPICS)]
        yield (
            str(i),
            f"{topic.title()} experiment {i}",
            f"Study of {topic} methods using benchmark sample {i} and a model with setting {i // 10 % 100}.",
            f"{2000 + i % 25}-{1 + (i // 25) % 12:02d}-01",
            now,
            now,
        )


def run(n):
    with TemporaryDirectory(prefix="ph-scale-") as d:
        db = LitReviewDB(Path(d) / "benchmark.sqlite3")
        db.init()
        store.init(db)
        with db.connect() as c:
            c.executemany(
                """INSERT INTO papers(source,source_id,title,abstract,authors_json,categories_json,
                published_at,created_at,last_seen_at) VALUES('synthetic',?,?,?,'[]','[]',?,?,?)""",
                rows(n),
            )
        start = perf_counter()
        jid = store.enqueue(db, "search_build", {"clusters": None, "parse_pending": False})
        store.run_one(db)
        with db.connect() as c:
            job = c.execute("SELECT status,error_msg FROM jobs WHERE id=?", (jid,)).fetchone()
        if job["status"] != "success":
            raise RuntimeError(job["error_msg"])
        path = index.edition(db)
        built = perf_counter()
        groups = index.clusters(path)
        hits = index.search_file(path, "acoustic", page_size=20)
        times = timeline(db, "year", "published")
        assert sum(g["size"] for g in groups) == times["total"] == n
        assert hits["total"] == (n + 9) // 10
        print(
            json.dumps(
                {
                    "synthetic_metadata_only": n,
                    "build_seconds": round(built - start, 2),
                    "groups": len(groups),
                    "cluster_members": sum(g["size"] for g in groups),
                    "acoustic_matches": hits["total"],
                    "years": times["periods"],
                    "timeline_total": times["total"],
                }
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20000)
    options = parser.parse_args()
    if options.count < 1:
        parser.error("count must be positive")
    run(options.count)
