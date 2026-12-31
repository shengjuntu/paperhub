"""Validate PDF files and conference URLs before opening or downloading."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from confgrab.adapters.interspeech import make_index_url


@lru_cache(maxsize=16384)
def _pdf_header(path, size, mtime, ctime):
    with open(path, "rb") as f:
        if b"%PDF-" not in f.read(1024):
            return False
        f.seek(max(0, size - 4096))
        return b"%%EOF" in f.read()


def valid_pdf(path, expected=None):
    if not path:
        return False
    try:
        stat = Path(path).stat()
        return (expected is None or stat.st_size == expected) and _pdf_header(
            str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        )
    except OSError:
        return False


def archive_url(value, year, suffix):
    url = urljoin(make_index_url(year), value)
    parts = urlsplit(url)
    if (
        parts.scheme not in ("https", "http")
        or parts.netloc.lower() not in ("www.isca-archive.org", "isca-archive.org")
        or not parts.path.startswith(f"/interspeech_{year}/")
        or not parts.path.endswith(suffix)
        or len(parts.path.split("/")) != 3
        or "%" in parts.path
        or "\\" in parts.path
    ):
        raise ValueError(f"条目链接与 Interspeech {year} 不符：{url}")
    return "https://www.isca-archive.org" + parts.path
