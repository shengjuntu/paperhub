from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path

from .db import LitReviewDB, utc_now
from .models import Paper

ARXIV_RE = re.compile(r"(?<!\d)(\d{4}\.\d{4,5})(?:v\d+)?(?!\d)")
SUPPORTED = {".pdf", ".txt", ".md", ".zip", ".docx", ".pptx", ".xlsx"}


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path, block_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(block_size), b""):
            h.update(block)
    return h.hexdigest()


def infer_paper_from_path(path: Path) -> Paper:
    stem = path.stem.replace("_", " ").replace("-", " ").strip()
    m = ARXIV_RE.search(path.name)
    source = "local"
    source_id = f"local:{path.resolve()}"
    html_url = None
    pdf_url = None
    if m:
        source = "arxiv"
        source_id = m.group(1)
        html_url = f"https://arxiv.org/abs/{source_id}"
        pdf_url = f"https://arxiv.org/pdf/{source_id}"
    return Paper(
        source=source,
        source_id=source_id,
        version="",
        title=stem or path.name,
        abstract="",
        authors=[],
        primary_category=None,
        categories=[],
        published_at=None,
        updated_at=None,
        pdf_url=pdf_url,
        html_url=html_url,
        raw={"local_path": str(path)},
    )


def scan_one(db: LitReviewDB, path: Path, hash_files: bool):
    st = path.stat()
    path = path.resolve()
    paper = infer_paper_from_path(path)
    digest = sha256_file(path) if hash_files else None
    mtime = _iso_from_ts(st.st_mtime)
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        file = con.execute("SELECT * FROM paper_files WHERE path=?", (str(path),)).fetchone()
        paper_inserted = False
        if file is not None and file["paper_id"] is not None:
            paper_id = file["paper_id"]
        else:
            same = con.execute(
                "SELECT DISTINCT paper_id FROM paper_files WHERE sha256=? AND paper_id IS NOT NULL LIMIT 2",
                (digest,),
            ).fetchall() if digest and paper.source == "local" else []
            if len(same) == 1:
                paper_id = same[0]["paper_id"]
            else:
                paper_id, paper_inserted = db.write_paper(con, paper, local_hint=True)
        file_inserted = file is None
        if file_inserted:
            con.execute(
                """INSERT INTO paper_files(path,paper_id,sha256,size_bytes,file_type,ctime,mtime,
                   discovered_at,parse_status) VALUES (?,?,?,?,?,?,?,?,'pending')""",
                (str(path), paper_id, digest, st.st_size, path.suffix[1:].lower(),
                 _iso_from_ts(st.st_ctime), mtime, utc_now()),
            )
        else:
            changed = (file["sha256"] != digest if file["sha256"] and digest else
                       (file["size_bytes"] is not None and file["size_bytes"] != st.st_size)
                       or (file["mtime"] is not None and file["mtime"] != mtime))
            con.execute(
                """UPDATE paper_files SET paper_id=?, sha256=?, size_bytes=?, mtime=?, ctime=?,
                   parse_status=CASE WHEN ? THEN 'pending' ELSE parse_status END,
                   error_msg=CASE WHEN ? THEN NULL ELSE error_msg END WHERE id=?""",
                (paper_id, digest or (None if changed else file["sha256"]), st.st_size, mtime,
                 _iso_from_ts(st.st_ctime), changed, changed, file["id"]),
            )
    return paper_id, paper_inserted, file_inserted


def scan_local(db: LitReviewDB, root: Path, *, recursive: bool = True, hash_files: bool = True, limit: int | None = None) -> dict[str, int]:
    root = Path(root)
    pattern = "**/*" if recursive else "*"
    seen = inserted_files = updated_files = inserted_papers = updated_papers = skipped = 0
    for path in root.glob(pattern):
        if limit is not None and seen >= limit:
            break
        if not path.is_file() or path.suffix.lower() not in SUPPORTED:
            continue
        seen += 1
        try:
            _, paper_inserted, file_inserted = scan_one(db, path, hash_files)
            if paper_inserted:
                inserted_papers += 1
            else:
                updated_papers += 1
            if file_inserted:
                inserted_files += 1
            else:
                updated_files += 1
        except Exception:
            skipped += 1
    return {
        "seen": seen,
        "inserted_files": inserted_files,
        "updated_files": updated_files,
        "inserted_papers": inserted_papers,
        "updated_papers": updated_papers,
        "skipped": skipped,
    }
