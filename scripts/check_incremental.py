"""Exercise initial import and incremental scanning in a disposable local workspace."""

import argparse
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

import fitz

from litreview_runtime.db import LitReviewDB
from paperhub.harvest import store, worker
from paperhub.vault import catalog


def run(directory, n, additions):
    root = directory / "Downloads"
    root.mkdir()
    with fitz.open() as doc:
        doc.new_page().insert_text((50, 80), "Incremental scanning test")
        base = doc.tobytes()

    def create(start, stop):
        for i in range(start, stop):
            target = root / f"group-{i % 100}" / f"item-{i:06}.pdf"
            target.parent.mkdir(exist_ok=True)
            # A distinct trailing comment keeps the small test PDFs byte-distinct.
            target.write_bytes(base + f"\n% sample {i}\n".encode())

    create(0, n)
    db = LitReviewDB(directory / "workspace" / "litreview.sqlite3")
    db.init()
    store.init(db)
    with db.connect() as c:
        catalog.save(c, str(root), auto_index=False)
        params = catalog.params(c.execute("SELECT * FROM vault_sources").fetchone())

    opened = set()
    active = False

    def audit(event, args):
        if active and event == "open" and isinstance(args[0], str) and args[0].lower().endswith(".pdf"):
            opened.add(Path(args[0]))

    sys.addaudithook(audit)

    def scan(label, total, expected):
        nonlocal active
        opened.clear()
        with db.connect() as c:
            job = store.enqueue(c, params)
        start = time.perf_counter()
        active = True
        assert worker.run_one(db)
        active = False
        elapsed = time.perf_counter() - start
        result = store.jobs(db, job)[0]
        originals = [p for p in opened if p.is_relative_to(root)]
        with db.connect() as c:
            details = c.execute("SELECT count(*) FROM harvest_items WHERE job=?", (job,)).fetchone()[0]
            blobs = c.execute("SELECT count(*) FROM vault_blobs").fetchone()[0]
        print(
            f"{label}: {elapsed:.3f}s, {len(originals)} source PDFs opened, "
            f"{result['skipped_pdf']} skipped, {details} queued, {blobs} stored",
            flush=True,
        )
        assert result["status"] == "success", result["error_msg"]
        assert result["found"] == result["done"] == blobs == total
        assert result["skipped_pdf"] == total - expected
        assert result["checked_pdf"] == len(originals) == details == expected
        if expected == 0:
            assert not opened

    # Keep SQLite open just as it is with other active workspace readers.
    with db.connect():
        scan("Initial import", n, n)
        scan("No changes", n, 0)
        create(n, n + additions)
        scan("Daily additions", n + additions, additions)
        scan("No further changes", n + additions, 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=20000)
    parser.add_argument("--add", type=int, default=5)
    args = parser.parse_args()
    if args.count < 1 or args.add < 1:
        parser.error("count and add must be positive")
    with TemporaryDirectory() as temp:
        run(Path(temp).resolve(), args.count, args.add)
