"""Read-only post-migration verification of every managed PDF and its file mapping."""

from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import sqlite3

from litreview_runtime.local_scan import sha256_file
from paperhub.config import db_path, load
from paperhub.vault.files import relative


def verify(database):
    failures = 0
    total = 0
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        c.execute("BEGIN")
        if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            print("SQLite integrity check failed")
            failures += 1
        for sha, rel, size in c.execute("SELECT sha,rel,size FROM vault_blobs"):
            total += 1
            try:
                path = database.parent / relative(sha)
                if (
                    rel == relative(sha)
                    and len(sha) == 64
                    and all(x in "abcdef0123456789" for x in sha)
                    and path.stat().st_size == size
                    and sha256_file(path) == sha
                ):
                    continue
            except OSError:
                pass
            print("Missing or damaged:", sha)
            failures += 1
        mismatch = c.execute("""SELECT count(*) FROM paper_files f LEFT JOIN vault_blobs b ON b.sha=f.sha256
              WHERE managed_rel IS NOT NULL AND (b.rel IS NULL OR b.rel<>f.managed_rel)""").fetchone()[0]
        failures += mismatch
        unowned = c.execute(
            "SELECT count(*) FROM paper_files WHERE file_type='pdf' AND managed_rel IS NULL"
        ).fetchone()[0]
        events = c.execute("SELECT count(*) FROM vault_events").fetchone()[0]
        print(
            f"PDFs: {total} | acquisition records: {events} | unmanaged PDFs: {unowned} | errors: {failures}"
        )
        return 1 if failures else (2 if unowned else 0)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("config", nargs="?")
    args = parser.parse_args()
    raise SystemExit(verify(Path(db_path(load(args.config)))))
