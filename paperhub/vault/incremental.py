"""Metadata-only discovery for stable source files and their managed copies."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys

from . import evidence


def revision(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def signature(st):
    return sys.platform + ":" + ":".join(map(str, revision(st)))


def history_key(p, path):
    # Only a change in records for this particular PDF should cause a recheck.
    rows = p.get("_history", {}).get(os.path.normcase(str(path)), ())
    if not rows:
        return ""
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def remember(c, event, p, path, st, managed):
    c.execute(
        """INSERT OR REPLACE INTO vault_checks(event,original,managed,history)
           VALUES(?,?,?,?)""",
        (event, signature(st), signature(managed.stat()), history_key(p, path)),
    )


class Scan:
    """Read one source's metadata once. Never use a cached row for a different origin."""

    def __init__(self, db, p):
        self.params = p
        self.base = db.path.resolve().parent
        self.rows = {}
        self.upgrades = []
        if p.get("full") or not p.get("source_id"):
            return
        with db.connect() as c:
            rows = c.execute(
                """SELECT e.original AS path,e.id,e.file_id,e.paper_id,b.rel,b.size,
                          f.parse_status,k.original,k.managed,k.history,
                          CASE WHEN k.event IS NULL THEN e.evidence END AS legacy
                   FROM vault_events e JOIN vault_blobs b ON e.sha=b.sha
                   JOIN paper_files f ON e.file_id=f.id AND e.sha=f.sha256
                       AND e.paper_id=f.paper_id AND f.managed_rel=b.rel
                   LEFT JOIN vault_checks k ON k.event=e.id
                   WHERE e.source=? AND e.current=1 AND e.root=? AND e.device=?""",
                (p["source_id"], p["root"], p["device"]),
            )
            self.rows = {r["path"]: r for r in rows}

    def hit(self, path):
        row = self.rows.get(str(path))
        if row is None:
            return None
        try:
            src = path.lstat()
            dest = (self.base / row["rel"]).lstat()
        except OSError:
            return None
        if not stat.S_ISREG(src.st_mode) or not stat.S_ISREG(dest.st_mode):
            return None
        if src.st_size != row["size"] or dest.st_size != row["size"]:
            return None
        key = history_key(self.params, path)
        if row["legacy"] is not None:
            # 0.8.0 preserved source timestamps and metadata, but no managed-file
            # signature. Initialize it from the local copy only after matching the source.
            old = json.loads(row["legacy"])
            if key or not old.get("mtime_ns") or not old.get("ctime_ns"):
                return None
            if any(old.get(k) != v for k, v in evidence.file_info(path, src).items()):
                return None
            self.upgrades.append((row["id"], signature(src), signature(dest), key))
        elif (row["original"], row["managed"], row["history"]) != (signature(src), signature(dest), key):
            return None
        return row

    def finish(self, c):
        if self.upgrades:
            c.executemany(
                "INSERT OR IGNORE INTO vault_checks(event,original,managed,history) VALUES(?,?,?,?)",
                self.upgrades,
            )
