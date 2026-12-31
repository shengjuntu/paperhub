"""Evidence is captured before copying. A file timestamp is never a confirmed download."""

import configparser
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit, urlunsplit, unquote

UTC = timezone.utc


def iso(dt):
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def ns(value):
    if value is None:
        return None
    try:
        return iso(datetime.fromtimestamp(value // 10**9, UTC).replace(microsecond=(value % 10**9) // 1000))
    except (OSError, OverflowError, ValueError):
        return None


def birth_ns(path, st):
    if hasattr(st, "st_birthtime_ns"):
        return st.st_birthtime_ns
    if os.name == "nt":
        return st.st_ctime_ns
    if sys.platform == "linux":
        # Linux statx ABI: mask @ 0, stx_btime {s64 sec, u32 nsec, ...} @ 80.
        import ctypes, struct

        try:
            buf = ctypes.create_string_buffer(256)
            if ctypes.CDLL(None).statx(-100, os.fsencode(path), 0x100, 0x800, buf) == 0:
                if struct.unpack_from("=I", buf)[0] & 0x800:
                    sec, nsec = struct.unpack_from("=qI", buf, 80)
                    return sec * 10**9 + nsec
        except (AttributeError, OSError, ValueError):
            pass
    return None


def clean_url(url):
    """Retain source host/path without credentials, signed queries or fragments."""
    try:
        parts = urlsplit(str(url or ""))
        if parts.scheme in ("http", "https") and parts.hostname:
            return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))[:4096]
    except ValueError:
        pass
    return None


def origin_info(path):
    result = {}
    if os.name == "nt":
        try:
            with open(str(path) + ":Zone.Identifier", "rb") as f:
                raw = f.read(65536)
            cfg = configparser.ConfigParser(interpolation=None, strict=False)
            cfg.read_string(
                raw.decode(
                    "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig", errors="replace"
                )
            )
            zone = cfg["ZoneTransfer"]
            result = dict(
                zone_id=zone.get("ZoneId"),
                url=clean_url(zone.get("HostUrl")),
                referrer=clean_url(zone.get("ReferrerUrl")),
            )
        except (OSError, KeyError, configparser.Error, UnicodeError):
            pass
    elif hasattr(os, "getxattr"):
        for key, name in (("url", "user.xdg.origin.url"), ("referrer", "user.xdg.referrer.url")):
            try:
                result[key] = clean_url(os.getxattr(path, name).decode("utf8", errors="replace"))
            except OSError:
                pass
    return result


def file_info(path, st):
    created = birth_ns(path, st)
    return dict(
        original_created_at=ns(created),
        original_modified_at=ns(st.st_mtime_ns),
        birth_ns=created,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=st.st_ctime_ns,
        ctime_role="creation" if os.name == "nt" else "metadata_change",
        platform=sys.platform,
        **origin_info(path),
    )


def pdf_info(path):
    import fitz

    try:
        with fitz.open(str(path), filetype="pdf") as d:
            return {"pages": d.page_count, "pdf": dict(d.metadata or {}), "encrypted": bool(d.needs_pass)}
    except Exception as exc:
        return {"metadata_error": type(exc).__name__}


def browser_records(filename, root):
    """Index completed downloads for this root from an explicitly selected local copy only."""
    if not filename:
        return {}
    result = {}
    base = os.path.normcase(os.path.abspath(root))

    def add(filename, row):
        key = os.path.normcase(os.path.normpath(filename))
        if key.lower().endswith(".pdf") and key.startswith(base.rstrip(os.sep) + os.sep):
            result.setdefault(key, []).append(row)

    def stamp(value, chrome):
        if not value or not isinstance(value, (int, float)) or value <= 0:
            return None
        try:
            if chrome:
                return iso(datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=value))
            return iso(datetime.fromtimestamp(value / 1000, UTC))
        except (OverflowError, ValueError, OSError):
            return None

    try:
        with closing(
            sqlite3.connect(Path(filename).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("PRAGMA trusted_schema=OFF")
            cols = {x[1] for x in c.execute("PRAGMA table_info(downloads)")}
            if {"target_path", "end_time", "state", "total_bytes"}.issubset(cols):
                extra = [key if key in cols else "NULL" for key in ("start_time", "hash", "referrer")]
                sql = (
                    "SELECT target_path,end_time,total_bytes,"
                    + ",".join(extra)
                    + " FROM downloads WHERE state=1 AND end_time>0"
                )
                for path, end, size, start, digest, ref in c.execute(sql):
                    if not path or not stamp(end, True):
                        continue
                    h = digest.hex() if isinstance(digest, bytes) and len(digest) == 32 else None
                    add(
                        path,
                        dict(
                            tool="Chromium",
                            start=stamp(start, True),
                            end=stamp(end, True),
                            size=size,
                            sha=h,
                            referrer=clean_url(ref),
                        ),
                    )
            else:
                sql = """SELECT p.url,max(CASE WHEN t.name='downloads/destinationFileURI' THEN a.content END),
                       max(CASE WHEN t.name='downloads/metaData' THEN a.content END)
                       FROM moz_annos a JOIN moz_anno_attributes t ON t.id=a.anno_attribute_id
                       JOIN moz_places p ON p.id=a.place_id WHERE t.name IN ('downloads/metaData','downloads/destinationFileURI')
                       GROUP BY p.id"""
                for url, target, meta in c.execute(sql):
                    if not target or not meta:
                        continue
                    try:
                        d = json.loads(meta)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(d, dict) or d.get("state") != 1 or not stamp(d.get("endTime"), False):
                        continue
                    path = unquote(urlsplit(target).path)
                    if os.name == "nt":
                        path = path.lstrip("/").replace("/", "\\")
                    add(
                        path,
                        dict(
                            tool="Firefox",
                            end=stamp(d["endTime"], False),
                            size=d.get("fileSize"),
                            url=clean_url(url),
                        ),
                    )
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise ValueError(
            "无法读取所选下载记录副本。请提供完整的 Chrome / Edge History 或 Firefox places.sqlite，或清空该选项。"
        ) from exc
    return result


def match(info, records, sha, size):
    for key in ("downloaded_at", "estimated_downloaded_at", "download_started_at", "browser_downloads"):
        info.pop(key, None)
    matched = []
    seen = set()
    for r in records:
        if r.get("sha") and r["sha"] != sha:
            continue
        if r.get("size") != size and not r.get("sha"):
            continue
        row = dict(r, confidence="hash" if r.get("sha") else "path_size")
        key = json.dumps(row, sort_keys=True)
        if key not in seen:
            seen.add(key)
            matched.append(row)
    matched.sort(key=lambda x: x["end"])
    if matched:
        info["browser_downloads"] = matched
    exact = [x for x in matched if x.get("sha")]
    if exact:
        info.update(
            downloaded_at=exact[0]["end"],
            download_started_at=exact[0].get("start"),
            time_source="browser_hash",
        )
    elif len(matched) == 1:
        info.update(estimated_downloaded_at=matched[0]["end"], time_source="browser_path_size")
    elif matched:
        info["time_source"] = "ambiguous"
    else:
        info["time_source"] = "unknown"
