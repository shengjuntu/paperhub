"""Download observations and their links to managed content, independent of scan jobs."""

import hashlib
import json
import ntpath
import re
from collections import defaultdict
from pathlib import Path

from litreview_runtime.db import utc_now

from . import browsers


def init(db):
    with db.connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS download_sources(
            id INTEGER PRIMARY KEY, path_key TEXT UNIQUE NOT NULL, path TEXT NOT NULL,
            name TEXT NOT NULL, browser TEXT NOT NULL, imported TEXT NOT NULL, summary TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS download_events(
            id INTEGER PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, browser TEXT NOT NULL,
            target TEXT NOT NULL, started TEXT, completed TEXT NOT NULL, size INTEGER, digest TEXT,
            url TEXT, referrer TEXT, native_id TEXT);
        CREATE TABLE IF NOT EXISTS download_origins(
            source INTEGER REFERENCES download_sources(id), event INTEGER REFERENCES download_events(id),
            PRIMARY KEY(source,event));
        CREATE INDEX IF NOT EXISTS download_origin_event ON download_origins(event);
        CREATE TABLE IF NOT EXISTS time_evidence(
            event INTEGER REFERENCES download_events(id), sha TEXT REFERENCES vault_blobs(sha),
            method TEXT NOT NULL, PRIMARY KEY(event,sha));
        CREATE INDEX IF NOT EXISTS time_sha ON time_evidence(sha,method);
        CREATE TABLE IF NOT EXISTS download_migrations(name TEXT PRIMARY KEY);
        """)
        c.execute("BEGIN IMMEDIATE")
        if c.execute("INSERT OR IGNORE INTO download_migrations VALUES('vault_082')").rowcount:
            for row in c.execute("""SELECT e.uid,e.original,e.sha,e.evidence,b.size FROM vault_events e
                JOIN vault_blobs b ON b.sha=e.sha WHERE e.downloaded IS NOT NULL
                OR instr(e.evidence,'"browser_downloads"')>0"""):
                capture(c, row["uid"], row["original"], row["sha"], row["size"], json.loads(row["evidence"]))


def _save(c, row, shas, method, source=None, uid=None):
    # A browser backup and the original profile describe the same download.
    # Paths, completion instants and digests also exist in pre-0.9 scan evidence.
    family = "Firefox" if row["tool"] == "Firefox" else "Chromium"
    identity = [family, browsers.path_key(row["target"]), row["end"], row.get("sha")]
    key = "paperhub:" + uid if uid else hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    created = c.execute(
        """INSERT OR IGNORE INTO download_events
        (fingerprint,browser,target,started,completed,size,digest,url,referrer,native_id)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            key,
            row["tool"],
            row["target"],
            row.get("start"),
            row["end"],
            row.get("size"),
            row.get("sha"),
            row.get("url"),
            row.get("referrer"),
            row.get("native_id"),
        ),
    )
    if created.rowcount:
        eid = created.lastrowid
    else:
        eid = c.execute("SELECT id FROM download_events WHERE fingerprint=?", (key,)).fetchone()[0]
        if source:
            c.execute(
                """UPDATE download_events SET
                browser=CASE WHEN browser='Chromium' THEN ? ELSE browser END,
                url=coalesce(url,?), native_id=coalesce(native_id,?) WHERE id=?""",
                (row["tool"], row.get("url"), row.get("native_id"), eid),
            )
    if source:
        c.execute("INSERT OR IGNORE INTO download_origins VALUES(?,?)", (source, eid))
    if method == "hash" and not created.rowcount:
        c.execute("DELETE FROM time_evidence WHERE event=? AND method='mismatch'", (eid,))
    for sha in shas:
        c.execute(
            """INSERT INTO time_evidence VALUES(?,?,?) ON CONFLICT(event,sha) DO UPDATE SET
            method=excluded.method WHERE time_evidence.method IN ('name_size','arxiv_size','url_size')
            AND excluded.method='path_size'""",
            (eid, sha, method),
        )
    return created.rowcount


def capture(c, uid, original, sha, size, info):
    """Backfill 0.8.2 and record future PaperHub/legacy per-directory downloads atomically."""
    if info.get("time_source") == "paperhub" and info.get("downloaded_at"):
        _save(
            c,
            dict(
                tool="PaperHub",
                target=original,
                sha=sha,
                size=size,
                url=info.get("url"),
                start=info.get("download_started_at"),
                end=info["downloaded_at"],
            ),
            [sha],
            "paperhub",
            uid=uid,
        )
    for row in info.get("browser_downloads", []):
        if row.get("end") and row.get("sha") in (None, sha):
            _save(c, dict(row, target=original), [sha], "hash" if row.get("sha") else "path_size")


def _arxiv(value):
    match = re.search(r"(?<![\d.])(\d{4}\.\d{4,5}v\d+)(?!\d)", value or "", re.I)
    return match.group(1).lower() if match else None


class Catalog:
    """Build small lookup maps once per import. No filesystem access or text indexing."""

    def __init__(self, c):
        self.known = set()
        self.paths, self.names, self.urls, self.arxiv = (defaultdict(set) for _ in range(4))
        for r in c.execute("""SELECT DISTINCT e.sha,e.original,e.source,b.size,
                json_extract(e.evidence,'$.url') url FROM vault_events e
                JOIN vault_blobs b ON b.sha=e.sha"""):
            sha, target, source, size, url = r
            self.known.add(sha)
            if url:
                self.urls[url, size].add(sha)
            if source is not None:
                self.paths[browsers.path_key(target), size].add(sha)
                self.names[ntpath.basename(target).casefold(), size].add(sha)
            for value in (target, url):
                key = _arxiv(value)
                if key:
                    self.arxiv[key, size].add(sha)

    def match(self, row):
        size, target, digest = row["size"], row["target"], row.get("sha")
        exact_path = self.paths.get((browsers.path_key(target), size))
        if digest:
            if digest in self.known:
                return {digest}, "hash"
            # Keep a diagnostic for a matching location with different content.
            return (exact_path, "mismatch") if exact_path else (None, None)
        if not size:
            return None, None
        if exact_path:
            return exact_path, "path_size"
        for index, key, method in [
            (self.urls, row.get("url"), "url_size"),
            (self.arxiv, _arxiv(row.get("url")) or _arxiv(target), "arxiv_size"),
            (self.names, ntpath.basename(target).casefold(), "name_size"),
        ]:
            hits = index.get((key, size)) if key else None
            if hits:
                return hits, method
        return None, None


def import_history(db, raw, browser, name):
    raw = raw.strip().strip('"')
    if raw.startswith(("\\\\", "//")):
        raise ValueError("请将历史文件复制到本机后再导入。")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("请填写历史数据库的绝对路径。")
    path = path.resolve()
    tool, records = browsers.read(path, browser)
    summary = dict(
        completed=len(records),
        with_sha=sum(bool(r.get("sha")) for r in records),
        confirmed=0,
        candidate=0,
        conflict=0,
        unmatched=0,
        new=0,
    )
    path_key = browsers.path_key(str(path))
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        prior = c.execute(
            "SELECT name,browser FROM download_sources WHERE path_key=?", (path_key,)
        ).fetchone()
        if prior and tool == "Chromium" and prior["browser"] in ("Chrome", "Edge"):
            tool = prior["browser"]
            for row in records:
                row["tool"] = tool
        label = name.strip() or (prior["name"] if prior else tool + " · " + path.parent.name)
        catalog = Catalog(c)
        c.execute(
            """INSERT INTO download_sources(path_key,path,name,browser,imported,summary)
            VALUES(?,?,?,?,?,'{}') ON CONFLICT(path_key) DO UPDATE SET
            name=excluded.name,browser=excluded.browser,imported=excluded.imported,path=excluded.path""",
            (path_key, str(path), label, tool, utc_now()),
        )
        sid = c.execute("SELECT id FROM download_sources WHERE path_key=?", (path_key,)).fetchone()[0]
        for row in records:
            shas, method = catalog.match(row)
            if not shas:
                summary["unmatched"] += 1
                continue
            group = (
                "confirmed"
                if method == "hash"
                else "conflict"
                if method == "mismatch" or len(shas) > 1
                else "candidate"
            )
            summary[group] += 1
            summary["new"] += _save(c, row, shas, method, sid)
        c.execute("UPDATE download_sources SET summary=? WHERE id=?", (json.dumps(summary), sid))
    return dict(id=sid, name=label, browser=tool, **summary)
