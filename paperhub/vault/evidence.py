"""Evidence is captured before copying. A file timestamp is never a confirmed download."""

import configparser
from datetime import datetime, timezone
import json
import os
import sys
from urllib.parse import urlsplit, urlunsplit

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
    from . import browsers

    base = os.path.normcase(os.path.abspath(root))
    _, rows = browsers.read(filename)
    for item in rows:
        key = os.path.normcase(os.path.normpath(item["target"]))
        if key.lower().endswith(".pdf") and key.startswith(base.rstrip(os.sep) + os.sep):
            # Keep the 0.8 scan fingerprint stable. Global history imports are independent.
            if item["tool"] == "Firefox":
                row = {k: item[k] for k in ("tool", "end", "size", "url")}
            else:
                row = {k: item[k] for k in ("start", "end", "size", "sha", "referrer")}
                row["tool"] = "Chromium"
            result.setdefault(key, []).append(row)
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
