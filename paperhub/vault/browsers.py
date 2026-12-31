"""Read completed PDF downloads only. Profile discovery never opens the databases."""

import configparser
import json
import ntpath
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .evidence import UTC, clean_url, iso


def path_key(value):
    """Windows history can be analysed on Linux after copying a workspace."""
    if ntpath.splitdrive(value)[0] or "\\" in value:
        return ntpath.normcase(ntpath.normpath(value))
    return os.path.normpath(value)


def discover():
    home = Path.home()
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
        chrome, edge = local / "Google/Chrome/User Data", local / "Microsoft/Edge/User Data"
        firefox = [Path(os.environ.get("APPDATA") or home / "AppData/Roaming") / "Mozilla/Firefox"]
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        chrome, edge = config / "google-chrome", config / "microsoft-edge"
        firefox = [home / ".mozilla/firefox", home / "snap/firefox/common/.mozilla/firefox"]
    found = {}

    def add(path, tool):
        try:
            if path.is_file():
                found[path_key(str(path.resolve()))] = dict(
                    browser=tool, name=tool + " · " + path.parent.name, path=str(path.resolve())
                )
        except OSError:
            pass

    for root, tool in [(chrome, "Chrome"), (edge, "Edge")]:
        for path in root.glob("*/History"):
            add(path, tool)
    for root in firefox:
        for pattern in ["Profiles/*/places.sqlite", "*/places.sqlite"]:
            for path in root.glob(pattern):
                add(path, "Firefox")
        cfg = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cfg.read(root / "profiles.ini", encoding="utf-8-sig")
            for section in cfg.sections():
                if section.startswith("Profile") and cfg.has_option(section, "Path"):
                    folder = Path(cfg[section]["Path"])
                    if not str(folder).startswith(("//", "\\\\")):
                        add(root / folder / "places.sqlite", "Firefox")
        except (configparser.Error, ValueError, OSError):
            pass
    return sorted(found.values(), key=lambda x: x["name"])


def _stamp(value, chrome):
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        base = datetime(1601 if chrome else 1970, 1, 1, tzinfo=UTC)
        dt = base + timedelta(microseconds=value * (1 if chrome else 1000))
        return iso(dt) if dt.year >= 1990 else None
    except (ValueError, OverflowError):
        return None


def _chromium(c, cols, tool):
    def col(name):
        return "d." + name if name in cols else "NULL"

    # Some sites serve a PDF under an extensionless target. Select only PDF records.
    filters = ["lower(substr(d.target_path,-4))='.pdf'"]
    for field in ("mime_type", "original_mime_type"):
        if field in cols:
            filters.append(f"lower(d.{field})='application/pdf'")
    pdf_filter = " OR ".join(filters)
    # Resolve the final URL in one pass, including on older unindexed History copies.
    urls = {}
    if (
        "id" in cols
        and c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='downloads_url_chains'"
        ).fetchone()
    ):
        for key, url in c.execute(f"""SELECT u.id,u.url FROM downloads_url_chains u
            JOIN downloads d ON d.id=u.id WHERE d.state=1 AND d.end_time>0
            AND ({pdf_filter}) ORDER BY u.chain_index"""):
            urls[key] = clean_url(url)
    fields = ",".join(col(n) for n in ("id", "guid", "start_time", "hash", "referrer", "received_bytes"))
    sql = f"""SELECT target_path,end_time,total_bytes,{fields} FROM downloads d
              WHERE state=1 AND end_time>0 AND ({pdf_filter})"""
    for path, end, size, key, guid, start, digest, ref, received in c.execute(sql):
        digest = digest.hex() if isinstance(digest, bytes) and len(digest) == 32 else None
        yield dict(
            tool=tool,
            target=path,
            start=_stamp(start, True),
            end=_stamp(end, True),
            size=size if isinstance(size, int) and size > 0 else received,
            sha=digest,
            url=urls.get(key),
            referrer=clean_url(ref),
            native_id=str(guid or key or "")[:128],
        )


def _firefox(c):
    sql = """SELECT p.id,p.url,max(CASE WHEN t.name='downloads/destinationFileURI' THEN a.content END),
          max(CASE WHEN t.name='downloads/metaData' THEN a.content END)
          FROM moz_annos a JOIN moz_anno_attributes t ON t.id=a.anno_attribute_id
          JOIN moz_places p ON p.id=a.place_id WHERE t.name IN ('downloads/metaData','downloads/destinationFileURI')
          GROUP BY p.id"""
    for key, url, target, meta in c.execute(sql):
        try:
            data = json.loads(meta)
            uri = urlsplit(target)
            if not isinstance(data, dict) or data.get("state") != 1 or uri.scheme != "file":
                continue
            path = unquote(uri.path)
            if uri.netloc and uri.netloc.lower() != "localhost":
                path = "//" + uri.netloc + path
            if re.match(r"^/[a-zA-Z]:/", path):
                path = path[1:].replace("/", "\\")
        except (ValueError, TypeError, AttributeError, UnicodeError, RecursionError):
            continue
        yield dict(
            tool="Firefox",
            target=path,
            end=_stamp(data.get("endTime"), False),
            size=data.get("fileSize"),
            url=clean_url(url),
            native_id=str(key),
        )


def read(filename, browser="auto"):
    """Use a consistent SQLite read transaction. A locked or invalid source is never saved."""
    try:
        path = Path(filename).resolve()
        if not path.is_file():
            raise ValueError("找不到历史数据库，请检查运行 PaperHub 的这台电脑上的路径。")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as c:
            c.executescript("PRAGMA query_only=ON; PRAGMA trusted_schema=OFF; BEGIN;")
            cols = {x[1] for x in c.execute("PRAGMA table_info(downloads)")}
            if {"target_path", "end_time", "state", "total_bytes"} <= cols:
                if browser == "Firefox":
                    raise ValueError("此文件为 Chromium 格式，请改用自动识别。")
                if browser == "auto":
                    parts = [s.lower() for s in path.parts]
                    browser = (
                        "Edge"
                        if {"edge", "microsoft-edge"}.intersection(parts)
                        else ("Chrome" if {"chrome", "google-chrome"}.intersection(parts) else "Chromium")
                    )
                rows = _chromium(c, cols, browser)
            else:
                if browser not in ("Firefox", "auto"):
                    raise ValueError("该文件不符合 Chrome / Edge History 格式。")
                browser = "Firefox"
                rows = _firefox(c)
            valid = []
            for r in rows:
                if not r["end"] or not isinstance(r["target"], str) or not r["target"]:
                    continue
                if browser == "Firefox" and not r["target"].lower().endswith(".pdf"):
                    continue
                if not isinstance(r["size"], int) or not 0 < r["size"] < 2**63:
                    r["size"] = None
                valid.append(r)
            return browser, valid
    except (sqlite3.Error, OSError, UnicodeError) as exc:
        raise ValueError(
            "无法读取下载记录。请退出浏览器后重试，或选取完整的 History / places.sqlite 副本。"
        ) from exc
