from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from tenacity import retry, retry_if_not_exception_type, stop_after_attempt, wait_exponential

from confgrab.fetch import FetchClient


@dataclass
class DownloadResult:
    path: str
    sha256: str
    nbytes: int


class DownloadStopped(Exception):
    """The caller wants to keep the partial file for a later resume."""


@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=8),
       retry=retry_if_not_exception_type(DownloadStopped), reraise=True)
def download_with_resume(client: FetchClient, url: str, out_path: str) -> DownloadResult:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    part = Path(str(out) + ".part")
    tag = Path(str(part) + ".validator")
    offset = part.stat().st_size if part.exists() and tag.exists() else 0
    headers = {"Accept-Encoding": "identity"}
    if offset:
        headers.update({"Range": f"bytes={offset}-", "If-Range": tag.read_text()})
    client.limiter.wait()
    with client.session.get(url, headers=headers, stream=True, timeout=client.timeout) as r:
        if r.status_code == 416:
            tag.unlink(missing_ok=True)
        r.raise_for_status()
        expected = None
        if r.status_code == 206:
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
            if not match or int(match[1]) != offset or int(match[2]) + 1 != int(match[3]):
                tag.unlink(missing_ok=True)
                raise ValueError("不完整的 Range 响应")
            expected = int(match[3])
        else:
            offset = 0
            if r.headers.get("Content-Length") and not r.headers.get("Content-Encoding"):
                expected = int(r.headers["Content-Length"])
        validator = r.headers.get("ETag") or r.headers.get("Last-Modified")
        with part.open("ab" if offset else "wb") as f:
            if validator:
                tag.write_text(validator)
            else:
                tag.unlink(missing_ok=True)
            progress = getattr(client, "progress", None)
            if progress:
                progress(offset, expected)
            for chunk in r.iter_content(65536 if progress else 262144):
                f.write(chunk)
                if progress:
                    progress(f.tell(), expected)
    size = part.stat().st_size
    if expected is not None and expected != size:
        raise ValueError(f"PDF 长度不完整 {size}/{expected}")
    digest = hashlib.sha256()
    with part.open("rb") as f:
        if b"%PDF-" not in f.read(1024):
            tag.unlink(missing_ok=True)
            raise ValueError("下载响应没有 PDF 文件头")
        f.seek(0)
        for chunk in iter(lambda: f.read(1048576), b""):
            digest.update(chunk)
    os.replace(part, out)
    tag.unlink(missing_ok=True)
    return DownloadResult(str(out), digest.hexdigest(), size)
