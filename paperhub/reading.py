"""A persistent single-file PDF queue, separate from acquisition and search."""

import argparse
import logging
import os
import re
import sys
import threading
import time
from importlib.util import find_spec
from pathlib import Path

from litreview_runtime.db import LitReviewDB
from litreview_runtime.parse_pipeline import parse_file_to_store

from .harvest.worker import workspace_lock

logger = logging.getLogger(__name__)


def default_backend():
    return "liteparse" if find_spec("liteparse") is not None else "simple"


def install(db):
    with db.connect() as c:
        # Install before any workers start. An existing parsed file needs only
        # the title pass. UPSERT also handles a replacement at the same path.
        c.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS reading_tasks(
          file_id INTEGER PRIMARY KEY REFERENCES paper_files(id) ON DELETE CASCADE,
          state TEXT NOT NULL DEFAULT 'waiting', attempts INTEGER NOT NULL DEFAULT 0,
          error TEXT, title TEXT, generation INTEGER NOT NULL DEFAULT 1);
        CREATE INDEX IF NOT EXISTS reading_order ON reading_tasks(state,file_id);
        CREATE TABLE IF NOT EXISTS reading_clock(id INTEGER PRIMARY KEY, seq INTEGER NOT NULL);
        INSERT OR IGNORE INTO reading_clock VALUES(1,0);
        CREATE TRIGGER IF NOT EXISTS reading_new AFTER INSERT ON paper_files
        WHEN NEW.file_type='pdf' AND NEW.paper_id IS NOT NULL BEGIN
          INSERT OR REPLACE INTO reading_tasks(file_id) VALUES(NEW.id);
          UPDATE reading_clock SET seq=seq+1;
        END;
        CREATE TRIGGER IF NOT EXISTS reading_repaired AFTER UPDATE OF parse_status ON paper_files
        WHEN NEW.parse_status='success' AND OLD.parse_status='failed' BEGIN
          UPDATE reading_tasks SET state='waiting', attempts=0, error=NULL WHERE file_id=NEW.id;
          UPDATE reading_clock SET seq=seq+1;
        END;
        CREATE TRIGGER IF NOT EXISTS reading_replace AFTER UPDATE ON paper_files
        WHEN NEW.file_type='pdf' AND NEW.paper_id IS NOT NULL AND
         (NEW.sha256 IS NOT OLD.sha256 OR NEW.paper_id IS NOT OLD.paper_id OR
          NEW.managed_rel IS NOT OLD.managed_rel OR NEW.path IS NOT OLD.path OR
          (NEW.parse_status='pending' AND OLD.parse_status IS NOT 'pending')) BEGIN
          INSERT INTO reading_tasks(file_id) VALUES(NEW.id)
          ON CONFLICT(file_id) DO UPDATE SET state='waiting', attempts=0, error=NULL,
            title=NULL, generation=generation+1;
          UPDATE reading_clock SET seq=seq+1;
        END;
        INSERT OR IGNORE INTO reading_tasks(file_id)
          SELECT id FROM paper_files WHERE file_type='pdf' AND paper_id IS NOT NULL;
        COMMIT;
        """)


def clean_title(text):
    text = " ".join(str(text or "").split()).strip(" -|")
    if not 5 <= len(text) <= 350 or not any(ch.isalpha() for ch in text):
        return ""
    if re.search(
        r"(?i)^(untitled|microsoft (word|powerpoint)|abstract\b|摘要|introduction\b|"
        r"proceedings of|arxiv\s*[:.]|https?://|doi\b|paper\s*#?\d*$|"
        r"(interspeech|icassp|cvpr)\s*\d{4}$)|\.(docx?|pdf|tex)$|@|�",
        text,
    ):
        return ""
    return text


def pdf_title(path):
    """Read just the first page. Never use running headers or a filename as a title."""
    import fitz

    with fitz.open(path) as doc:
        if not doc.page_count or doc.needs_pass:
            raise ValueError("空白或受保护的 PDF")
        page = doc[0]
        meta = clean_title((doc.metadata or {}).get("title"))
        if meta.casefold() == path.stem.casefold() and not re.search(r"\s", meta):
            meta = ""
        lines = []
        for block in page.get_text(
            "dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
        )["blocks"]:
            for line in block.get("lines", ()):
                _, y, _, bottom = line["bbox"]
                if y > page.rect.height * 0.47 or abs(line["dir"][1]) > 0.15:
                    continue
                spans = [s for s in line["spans"] if s["text"].strip()]
                if not spans:
                    continue
                raw = "".join(s["text"] for s in line["spans"]).strip()
                if re.match(
                    r"(?i)^(abstract\b|摘要|keywords|arxiv[: ]|doi:|https?://|\d+$)",
                    raw,
                ):
                    continue
                size = max(s["size"] for s in spans)
                lines.append((y, bottom, size, raw))
        lines.sort()
        if not lines:
            return meta
        # A title may span several independent text blocks.
        largest = max(x[2] for x in lines)
        pos = next(i for i, x in enumerate(lines) if x[2] >= largest * 0.95)
        start = lines[pos]
        group = [start]
        for ln in lines[pos + 1 : pos + 4]:
            if abs(ln[2] - start[2]) > 0.08 * largest or ln[0] - group[-1][1] > largest:
                break
            if ln[0] <= group[-1][0] + largest * 0.4 or re.match(
                r"(?i)^(by |university |[0-9.]+ )", ln[3]
            ):
                break
            if re.search(r"[,，].*[,，]|@|\d[*†]", ln[3]):
                break
            group.append(ln)
        heading = clean_title(" ".join(x[3] for x in group))
        if meta and (
            not heading or meta.casefold() in heading.casefold() or largest < 13
        ):
            return meta
        if largest >= 12 and start[0] < page.rect.height * 0.36 and heading:
            return heading
        return meta


def recover(db):
    with db.connect() as c:
        # At most two attempts after a native crash. Don't let a damaged PDF
        # starve the rest of the library on every restart.
        c.execute("""UPDATE paper_files SET parse_status='failed',error_msg='后台解析多次中断'
                     WHERE id IN (SELECT file_id FROM reading_tasks WHERE state='running'
                     AND attempts>=3) AND parse_status='pending'""")
        c.execute("""UPDATE reading_tasks SET state=CASE WHEN attempts>=3 THEN 'failed' ELSE 'waiting' END
                     WHERE state='running'""")


def run_one(db):
    with db.connect() as c:
        if not c.execute(
            "SELECT 1 FROM reading_tasks WHERE state='waiting' LIMIT 1"
        ).fetchone():
            return False
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("""SELECT t.generation,f.id,f.paper_id,f.parse_status,f.sha256,
                           disk_path(f.path,f.managed_rel) disk,p.title,
                           json_extract(p.raw_json,'$.local_path') original
                    FROM reading_tasks t JOIN paper_files f ON f.id=t.file_id
                    JOIN papers p ON p.id=f.paper_id WHERE t.state='waiting'
                    ORDER BY t.file_id LIMIT 1""").fetchone()
        if not row:
            return False
        fid = row["id"]
        c.execute(
            "UPDATE reading_tasks SET state='running', attempts=attempts+1 WHERE file_id=?",
            (fid,),
        )
    path = Path(row["disk"])
    error, title = None, ""
    try:
        if row["parse_status"] in (None, "pending"):
            result = parse_file_to_store(
                db,
                file_id=fid,
                path=path,
                paper_id=row["paper_id"],
                backend_name=default_backend(),
                ocr_enabled=False,
                num_workers=1,
                automatic=True,
            )
            if result["status"] != "success":
                error = result.get("error_msg") or "正文解析失败"
        if row["original"]:
            try:
                title = pdf_title(path)
            except Exception as exc:
                # A title lookup cannot invalidate an otherwise readable document.
                logger.debug("Title unavailable for file %s: %s", fid, exc)
    except Exception as exc:
        error = str(exc)[:400]
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if not c.execute(
            """UPDATE reading_tasks SET state=?,error=?,title=?
                         WHERE file_id=? AND generation=? AND state='running'""",
            ("failed" if error else "done", error, title, fid, row["generation"]),
        ).rowcount:
            return True
        if error:
            c.execute(
                """UPDATE paper_files SET parse_status='failed',error_msg=?
                         WHERE id=? AND coalesce(parse_status,'pending')='pending'""",
                (error, fid),
            )
        if not title and row["original"]:
            c.execute(
                """UPDATE papers SET title=?,raw_json=json_remove(raw_json,'$.reading_title')
                        WHERE id=? AND title=json_extract(raw_json,'$.reading_title')
                        AND json_extract(raw_json,'$.local_path')=? AND NOT EXISTS
                        (SELECT 1 FROM paper_files WHERE paper_id=? AND id!=?)""",
                (
                    file_hint(row["original"]),
                    row["paper_id"],
                    row["original"],
                    row["paper_id"],
                    fid,
                ),
            )
        if title:
            # Protect richer catalogue data and edits that arrived during parsing.
            c.execute(
                """UPDATE papers SET title=?,raw_json=json_set(raw_json,'$.reading_title',?)
                       WHERE id=? AND title=? AND json_extract(raw_json,'$.local_path')=?
                       AND (title=? OR title=json_extract(raw_json,'$.reading_title'))""",
                (
                    title,
                    title,
                    row["paper_id"],
                    row["title"],
                    row["original"],
                    file_hint(row["original"]),
                ),
            )
        c.execute("UPDATE reading_clock SET seq=seq+1")
    return True


def file_hint(original):
    return (
        Path(original.replace("\\", "/"))
        .stem.replace("_", " ")
        .replace("-", " ")
        .strip()
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--parent-pipe", action="store_true")
    args = parser.parse_args()
    if args.parent_pipe:

        def watch():
            sys.stdin.buffer.read()
            os._exit(0)

        threading.Thread(target=watch, daemon=True).start()
    db = LitReviewDB(args.db)
    while True:
        with workspace_lock(str(db.path) + ".reading") as locked:
            if locked:
                recover(db)
                while True:
                    try:
                        time.sleep(0.04 if run_one(db) else 1)
                    except Exception:
                        logger.exception("后台解析")
                        recover(db)
                        time.sleep(2)
        time.sleep(1)


if __name__ == "__main__":
    main()
