from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .local_scan import sha256_file
from .db import LitReviewDB
from .extract.pdf_parse import ParseOptions, load_backend
from .extract.pdf_parse.base import ParseResult
from uuid import uuid4
from .search import chunk_text


def _serialise_result(result: ParseResult) -> dict[str, Any]:
    return {
        "backend": result.backend,
        "status": result.status,
        "quality": {
            "score": result.quality.score,
            "ok": result.quality.ok,
            "reasons": result.quality.reasons,
            "metrics": result.quality.metrics,
        },
        "pages": [
            {"page_no": p.page_no, "text": p.text, "markdown": p.markdown, "screenshot_path": p.screenshot_path, "blocks": p.blocks}
            for p in result.pages
        ],
        "artifacts": result.artifacts,
        "error_msg": result.error_msg,
    }


def _write_parse_files(out_dir: Path, result: ParseResult, text: str) -> tuple[str | None, str | None, str | None, dict[str, Any]]:
    md_path = None
    txt_path = None
    json_path = None
    if result.markdown:
        p = out_dir / f"parse_{result.backend}.md"
        p.write_text(result.markdown, encoding="utf-8")
        md_path = str(p)
    if text:
        p = out_dir / f"parse_{result.backend}.txt"
        p.write_text(text, encoding="utf-8")
        txt_path = str(p)
    serial = _serialise_result(result)
    p = out_dir / f"parse_{result.backend}.json"
    p.write_text(json.dumps(serial, ensure_ascii=False, indent=2), encoding="utf-8")
    json_path = str(p)
    return md_path, txt_path, json_path, serial


def parse_file_to_store(
    db: LitReviewDB,
    *,
    file_id: int,
    path: Path,
    paper_id: int | None,
    backend_name: str = "liteparse",
    allow_cloud: bool = False,
    fallback_simple: bool = True,
    fallback_on_low_quality: bool = False,
    save_screenshots: bool = False,
    ocr_enabled: bool = True,
    ocr_language: str = "eng",
    ocr_server_url: str | None = None,
    tessdata_path: str | None = None,
    max_pages: int | None = None,
    target_pages: str | None = None,
    dpi: int = 150,
    preserve_very_small_text: bool = False,
    password: str | None = None,
    quiet: bool = True,
    num_workers: int = 4,
    automatic: bool = False,
) -> dict[str, object]:
    out_dir = db.path.resolve().parent / "artifacts" / db.path.name / f"file_{file_id}" / uuid4().hex
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        stat=path.stat()
        file_revision=f"{stat.st_size}:{stat.st_mtime_ns}"
        file_sha256=sha256_file(path) if path.suffix.lower()==".pdf" else None
    except OSError:
        file_revision=None
        file_sha256=None
    options = ParseOptions(
        output_dir=out_dir,
        allow_cloud=allow_cloud,
        save_screenshots=save_screenshots,
        ocr_enabled=ocr_enabled,
        ocr_language=ocr_language,
        ocr_server_url=ocr_server_url,
        tessdata_path=tessdata_path,
        max_pages=max_pages,
        target_pages=target_pages,
        dpi=dpi,
        preserve_very_small_text=preserve_very_small_text,
        password=password,
        quiet=quiet,
        num_workers=num_workers,
    )
    backend = load_backend(backend_name)
    first = backend.parse(path, options)
    result = first
    fallback_used = False
    fallback_reason: str | None = None
    if fallback_simple and backend_name != "simple":
        should_fallback = first.status != "success" or (fallback_on_low_quality and not first.quality.ok)
        if should_fallback:
            fallback_reason = first.error_msg or "; ".join(first.quality.reasons) or "low quality"
            result = load_backend("simple").parse(path, ParseOptions(output_dir=out_dir, max_pages=max_pages, target_pages=target_pages, quiet=True))
            fallback_used = True
            result.artifacts.append({
                "type": "fallback",
                "from_backend": backend_name,
                "reason": fallback_reason,
                "first_quality_score": first.quality.score,
                "first_status": first.status,
            })
    if file_sha256:
        after=path.stat()
        if (after.st_mtime_ns,after.st_size,after.st_ino)!=(stat.st_mtime_ns,stat.st_size,stat.st_ino):
            raise ValueError("解析期间 PDF 已更换，请重试")
    text = result.plain_text or result.markdown or ""
    md_path, txt_path, json_path, serial = _write_parse_files(out_dir, result, text)
    diagnostics = {
        "requested_backend": backend_name,
        "file_revision": file_revision,
        "file_sha256": file_sha256,
        "actual_backend": result.backend,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "requested_options": {
            "allow_cloud": allow_cloud,
            "fallback_simple": fallback_simple,
            "fallback_on_low_quality": fallback_on_low_quality,
            "save_screenshots": save_screenshots,
            "ocr_enabled": ocr_enabled,
            "ocr_language": ocr_language,
            "ocr_server_url": ocr_server_url,
            "tessdata_path": tessdata_path,
            "max_pages": max_pages,
            "target_pages": target_pages,
            "dpi": dpi,
            "preserve_very_small_text": preserve_very_small_text,
            "quiet": quiet,
            "num_workers": num_workers,
        },
        "quality": serial.get("quality"),
        "artifacts": serial.get("artifacts") or [],
        "first_attempt": _serialise_result(first) if fallback_used else None,
    }
    literal=any(a.get("name")=="literal_pdf_fallback" for a in serial.get("artifacts", []))
    if serial["pages"] and not literal:
        chunks=[{**ch,"page_start":pg["page_no"],"page_end":pg["page_no"]}
                for pg in serial["pages"] for ch in chunk_text(pg.get("text") or pg.get("markdown") or "")]
    else:
        chunks=chunk_text(text)
    # Publish pages, chunks and status together. A killed worker leaves a pending file.
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        current = con.execute("SELECT paper_id,sha256,parse_status FROM paper_files WHERE id=?", (file_id,)).fetchone()
        if current is None or current["paper_id"] != paper_id or (
            file_sha256 and current["sha256"] and file_sha256 != current["sha256"] and automatic
        ):
            raise ValueError("文件已经变化，请重新检查")
        if automatic and current["parse_status"] not in (None, "pending"):
            raise ValueError("该文件已由其他任务解析")
        run_id = db.create_parse_run(
            connection=con,
            file_id=file_id,
            paper_id=paper_id,
            backend=result.backend,
            status=result.status,
            quality_score=result.quality.score,
            page_count=len(result.pages),
            text_chars=len(text),
            markdown_path=md_path,
            text_path=txt_path,
            json_path=json_path,
            error_msg=result.error_msg,
            diagnostics=diagnostics,
        )
        db.save_pages(run_id, paper_id=paper_id, file_id=file_id, pages=serial["pages"], connection=con)
        db.replace_chunks(run_id, paper_id=paper_id, file_id=file_id, chunks=chunks, connection=con)
    return {
        "parse_run_id": run_id,
        "backend": result.backend,
        "requested_backend": backend_name,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "status": result.status,
        "quality_score": result.quality.score,
        "quality_ok": result.quality.ok,
        "quality_reasons": result.quality.reasons,
        "quality_metrics": result.quality.metrics,
        "page_count": len(result.pages),
        "chunk_count": len(chunks),
        "artifact_count": len(result.artifacts),
        "error_msg": result.error_msg,
    }
