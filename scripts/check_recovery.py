"""Repeatable recovery benchmark. All metadata and browser histories are synthetic."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from litreview_runtime.db import LitReviewDB, utc_now

from paperhub.harvest import store
from paperhub.plugins import timeline
from paperhub.vault import catalog, downloads, recovery


def run():
    with TemporaryDirectory(prefix="ph-downloads-") as tmp:
        root = Path(tmp)
        db = LitReviewDB(root / "workspace.db")
        db.init()
        store.init(db)
        now, n = utc_now(), 20000
        history = root / "History"
        with db.connect() as c, closing(sqlite3.connect(history)) as h:
            sid = catalog.save(c, r"D:\Download")
            h.execute("CREATE TABLE downloads(target_path,state,end_time,total_bytes,hash)")
            for i in range(1, n + 1):
                sha = f"{i:064x}"
                path = rf"D:\Download\topic\{i}.pdf"
                c.execute(
                    """INSERT INTO papers(source,source_id,title,authors_json,categories_json,
                    created_at,last_seen_at) VALUES('synthetic',?,?,'[]','[]',?,?)""",
                    (str(i), f"Paper {i}", now, now),
                )
                c.execute("INSERT INTO vault_blobs VALUES(?,?,?,'{}',?)", (sha, sha, 100 + i, now))
                c.execute(
                    """INSERT INTO vault_events(uid,source,rel,sha,paper_id,file_id,kind,
                    original,device,root,captured,evidence,stamp) VALUES(?,?,?,?,?,?,'local',?,'PC',?,?,'{}','')""",
                    (sha, sid, f"{i}.pdf", sha, i, i, path, r"D:\Download", now),
                )
                if i > 19000:
                    continue
                digest = bytes.fromhex(sha) if i <= 16000 else (None if i <= 18000 else b"x" * 32)
                target = rf"D:\Download\old-{i}.pdf" if i <= 16000 else path
                end = 13253932800000000 + i * 3600000000
                h.execute("INSERT INTO downloads VALUES(?,1,?,?,?)", (target, end, i + 100, digest))
                if i <= 1000:
                    h.execute(
                        "INSERT INTO downloads VALUES(?,1,?,?,?)", (target, end + 1000000, i + 100, digest)
                    )
            h.commit()
        clock = perf_counter()
        one = downloads.import_history(db, str(history), "Chrome", "Synthetic")
        imported = perf_counter()
        two = downloads.import_history(db, str(history), "Chrome", "Synthetic")
        repeated = perf_counter()
        assert one["new"] == 20000 and two["new"] == 0
        with db.connect() as c:
            report = recovery.report(c, None, "all", "", 1)
            assert report["counts"] == dict(confirmed=16000, candidate=2000, conflict=1000, unknown=1000)
            assert len({r["event_id"] for r in recovery.verified(c, None, "")}) == 17000
        analysed = perf_counter()
        for basis, total in (("downloaded", 16000), ("last_download", 16000), ("downloads", 17000)):
            result = timeline.downloads(db, "month", basis, None, 1, 25, "Asia/Shanghai", None, "")
            assert result["total"] == total and result["missing"] == 4000
        done = perf_counter()
        print(
            json.dumps(
                dict(
                    synthetic_papers=n,
                    counts=report["counts"],
                    events=17000,
                    duplicate_import_new=two["new"],
                    import_seconds=round(imported - clock, 3),
                    repeat_seconds=round(repeated - imported, 3),
                    analysis_seconds=round(analysed - repeated, 3),
                    three_timelines_seconds=round(done - analysed, 3),
                )
            )
        )


if __name__ == "__main__":
    run()
