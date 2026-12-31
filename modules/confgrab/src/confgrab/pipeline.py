from __future__ import annotations
import os
from datetime import datetime, timezone
from pathlib import Path
from tqdm import tqdm

from confgrab.model import PaperRecord
from confgrab.state import StateDB
from confgrab.storage import ParquetWriter, pdf_path
from confgrab.downloader import download_with_resume
from confgrab.fetch import FetchClient

def run(adapter, *, year: int, out_dir: str, state_db: str, download_pdf: bool = True,
        parquet_batch: int = 500, skip_ok: bool = True):
    Path(state_db).parent.mkdir(parents=True, exist_ok=True)
    db = StateDB(state_db)
    writer = ParquetWriter(out_dir, batch_size=parquet_batch)
    try:
        for rec in tqdm(adapter.iter_papers(year), desc=f"{adapter.venue} {year}"):
            try:
                if rec.status == "failed":
                    raise ValueError(rec.error or "Conference metadata unavailable")
                previous = db.get_file(rec.paper_id, rec.venue, rec.year)
                cached = False
                if previous and previous[0] and previous[3] == rec.pdf_url:
                    target = Path(out_dir) / previous[0]
                    cached = target.is_file() and target.stat().st_size == previous[2]
                    if cached:
                        rec.pdf_path, rec.pdf_sha256, rec.pdf_bytes = previous[:3]
                if download_pdf and rec.pdf_url and not (skip_ok and cached):
                    out_pdf = pdf_path(out_dir, rec.venue, rec.year, rec.paper_id)
                    dl = download_with_resume(adapter.client, rec.pdf_url, out_pdf)
                    rec.pdf_path = os.path.relpath(dl.path, out_dir)
                    rec.pdf_sha256 = dl.sha256
                    rec.pdf_bytes = dl.nbytes
                    rec.status = "ok"
                else:
                    rec.status = "skipped" if cached and skip_ok else "ok"
            except Exception as e:
                rec.status = "failed"
                rec.error = repr(e)

            now = datetime.now(timezone.utc).isoformat()
            db.upsert(
                paper_id=rec.paper_id, venue=rec.venue, year=int(rec.year),
                html_url=rec.html_url, pdf_url=rec.pdf_url,
                status="ok" if rec.status in ("ok","skipped") else rec.status,
                last_error=rec.error, pdf_path=rec.pdf_path, pdf_sha256=rec.pdf_sha256,
                pdf_bytes=rec.pdf_bytes, updated_ts=now
            )
            writer.add(rec.to_dict())
    finally:
        writer.close()
        db.close()
