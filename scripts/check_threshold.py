"""Fast simulation of 200 daily metadata batches at the default 5 percent threshold."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from contextlib import closing
from itertools import islice

from litreview_runtime.db import LitReviewDB
from paperhub.discovery import index, store
from paperhub.storage import readonly
from check_scale import rows


def run():
    with TemporaryDirectory(prefix="paperhub-threshold-") as directory:
        db = LitReviewDB(Path(directory) / "ws.db")
        db.init()
        store.init(db)
        source = iter(rows(21000))
        start = perf_counter()
        path = None
        for day in range(201):
            with db.connect() as c:
                c.executemany(
                    """INSERT INTO papers(source,source_id,title,abstract,authors_json,
                    categories_json,published_at,created_at,last_seen_at)
                    VALUES('synthetic',?,?,?,'[]','[]',?,?,?)""",
                    islice(source, 5 if day else 20000),
                )
            j = store.enqueue(db, "search_build", {"mode": "incremental"})
            assert store.run_one(db)
            with db.connect() as c:
                status, raw, err = c.execute(
                    """SELECT j.status,d.result,j.error_msg FROM discovery_jobs d
                    JOIN jobs j ON j.id=d.id WHERE d.id=?""",
                    (j,),
                ).fetchone()
            assert status == "success", err
            result = json.loads(raw)
            if day == 0:
                path = index.edition(db)
                baseline = result["topics"]["model_job"]
            else:
                assert result["indexed"] == result["examined"] == result["assigned"] == 5
                assert result["trained"] == 0 and result["topics"]["model_job"] == baseline
                assert index.edition(db) == path
            assert result["documents"] == 20000 + 5 * day
            assert result["topics"]["added"] == 5 * day and result["topics"]["trigger"] == 1000
            assert bool(result.get("cluster_job")) == (day == 200)
            if day in (0, 1, 100, 199, 200):
                print(
                    day,
                    result["documents"],
                    result["indexed"],
                    result["topics"]["added"],
                    result.get("cluster_job"),
                    flush=True,
                )
        assert store.run_one(db)
        with closing(readonly(path)) as c:
            updated = index.summary(c, 500)
        assert updated["index_job"] == j and updated["topics"]["added"] == 0
        assert updated["topics"]["baseline"] == 21000 and updated["topics"]["trigger"] == 1050
        assert updated["topics"]["model_job"] == result["cluster_job"]
        assert not store.run_one(db)
        assert index.search_file(path, "acoustic")["total"] == 2100
        print("OK", round(perf_counter() - start, 3), updated)


if __name__ == "__main__":
    run()
