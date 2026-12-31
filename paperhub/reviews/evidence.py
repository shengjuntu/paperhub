"""Resolve a selected quotation and preserve its origin before a review can cite it."""

import hashlib
import json
import os
import tempfile

from pathlib import Path


from paperhub.discovery.pages import current_pages

from . import store


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def sources(db, cfg, pid, key=None, *, with_text=False):
    """List lightweight locators, or return exactly one source text and its revision token."""
    result = []

    def add(name, text, **meta):
        if text and text.strip() and (key is None or key == name):
            record = {"key": name, **meta}
            if key or with_text:
                record.update(text=text, token=digest(store.dump([name, meta, text])))
            result.append(record)

    with db.connect() as c:
        c.execute("BEGIN")
        paper = store.one(c, "SELECT * FROM papers WHERE id=?", (pid,), "论文不存在")
        add(
            "abstract",
            paper["abstract"],
            kind="abstract",
            label="题录摘要",
            revision=paper["version"],
        )
        if key is None or key.startswith(("page/", "text/")):
            file, pages = current_pages(c, pid)
            for page in pages:
                run, num = page["parse_run_id"], page["page_no"]
                info = c.execute(
                    "SELECT diagnostics_json FROM paper_parse_runs WHERE id=?", (run,)
                ).fetchone()
                diag = json.loads(info[0] or "{}")
                paged = Path(file["path"]).suffix.lower() == ".pdf" and not any(
                    a.get("name") == "literal_pdf_fallback"
                    for a in diag.get("artifacts") or []
                )
                prefix = "page" if paged else "text"
                add(
                    f"{prefix}/{num}",
                    page["text"],
                    kind=prefix,
                    label=f"PDF 第 {num} 页" if paged else "解析文本（无页码）",
                    page=num if paged else None,
                    file_id=file["id"],
                    filename=Path(file["path"]).name,
                    run=run,
                    revision=diag.get("file_revision"),
                    sha256=diag.get("file_sha256"),
                )

    if key:
        if not result:
            raise store.Missing("原文位置已变更或没有文本，请重新选择")
        return result[0]
    return result


def pdf_dir(db):
    return db.path.parent / (db.path.name + ".review-files") / "pdf"


def archived_pdf(db,sha):
    import re
    from paperhub.vault.files import relative
    if not re.fullmatch(r"[0-9a-f]{64}",str(sha)):
        raise store.Missing("此引文没有 PDF 副本")
    blob=db.path.resolve().parent/relative(sha)
    return blob if blob.is_file() else pdf_dir(db)/(sha+".pdf")


def copy_referenced_pdfs(snapshot, source_db, target_db):
    """Copy only immutable PDFs referenced by this SQLite backup before publishing the new DB."""
    import re
    import shutil

    from litreview_runtime.local_scan import sha256_file

    queries=[]
    for table,column,field in [("review_evidence","record","pdf_sha256"),("train_chunks","location","archived_pdf")]:
        if snapshot.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
            queries.append(f"SELECT DISTINCT json_extract({column},'$.{field}') sha FROM {table} WHERE sha IS NOT NULL")
    if not queries:return
    rows=snapshot.execute(" UNION ".join(queries))
    source_dir = pdf_dir(source_db)
    target_dir = pdf_dir(target_db)
    for (sha,) in rows:
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ValueError("证据 PDF 校验码无效")
        if snapshot.execute("SELECT 1 FROM vault_blobs WHERE sha=?",(sha,)).fetchone():
            # The managed original has already been copied and verified by the snapshot operation.
            continue
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = target_dir / (sha + ".pdf")
        if dest.exists():
            if sha256_file(dest) != sha:
                raise ValueError(f"目标目录中的证据 PDF 校验失败 {sha}")
            continue
        with tempfile.NamedTemporaryFile(dir=target_dir, delete=False) as stream:
            tmp = Path(stream.name)
        try:
            shutil.copyfile(source_dir / dest.name, tmp)
            if sha256_file(tmp) != sha:
                raise ValueError(f"证据 PDF 校验失败 {sha}")
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)


def file_revision(stat):
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def archive_pdf(db, src, page_text):
    expected = src["revision"]
    file_id = src["file_id"]
    if not expected:
        return None
    with db.connect() as c:
        row = store.one(
            c, "SELECT disk_path(path,managed_rel),managed_rel FROM paper_files WHERE id=?", (file_id,), "文件记录不存在"
        )
    source = Path(row[0])
    if not source.is_file():
        sha = src.get("sha256")
        return sha if sha and (pdf_dir(db) / (sha + ".pdf")).is_file() else None
    if row[1] and src.get("sha256"):
        from litreview_runtime.local_scan import sha256_file
        if sha256_file(source)!=src["sha256"]:
            raise store.Conflict("托管文件与引文内容不一致，请重新核对原件")
        return src["sha256"]
    dest = pdf_dir(db)
    dest.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with source.open("rb") as inp:
            if file_revision(os.fstat(inp.fileno())) != expected:
                raise store.Conflict("PDF 已更换，请重新解析此页再摘录")
            h = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=dest, delete=False) as out:
                tmp = Path(out.name)
                while data := inp.read(1024 * 1024):
                    out.write(data)
                    h.update(data)
                out.flush()
                os.fsync(out.fileno())
            if file_revision(os.fstat(inp.fileno())) != expected:
                raise store.Conflict("复制期间 PDF 已变更，请重新解析")
        if src["sha256"]:
            if h.hexdigest() != src["sha256"]:
                raise store.Conflict("PDF 内容与解析版本不符，请重新解析")
        else:
            # Older parsers recorded only size/mtime. Bind bytes only if the actual page matches.
            import fitz

            try:
                with fitz.open(tmp) as doc:
                    if (
                        doc[src["page"] - 1].get_text("text").strip()
                        != page_text.strip()
                    ):
                        return None
            except (RuntimeError, ValueError, IndexError):
                return None
        target = dest / (h.hexdigest() + ".pdf")
        if not target.is_file():
            os.replace(tmp, target)
        return h.hexdigest()
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def capture(db, cfg, tid, pid, req):
    def included(c):
        if not c.execute(
            "SELECT 1 FROM radar_feedback WHERE topic=? AND paper_id=? AND choice='keep'",
            (tid, pid),
        ).fetchone():
            raise store.Conflict("请先把这篇论文纳入本专题")

    with db.connect() as c:
        included(c)
        paper = dict(
            store.one(
                c,
                "SELECT id,title,source,source_id,version,doi,html_url FROM papers WHERE id=?",
                (pid,),
                "论文不存在",
            )
        )
    src = sources(db, cfg, pid, req.key)
    body, token = src.pop("text"), src.pop("token")
    if token != req.token:
        raise store.Conflict("原文已更新，请重新选择摘录")
    offset = body.find(req.quote) if req.offset is None else req.offset
    if offset < 0 or not body.startswith(req.quote, offset) or not req.quote.strip():
        raise store.Conflict("摘录必须与所选原文连续、逐字一致")
    sha = archive_pdf(db, src, body) if src["kind"] == "page" else None
    record = {
        "paper_id": pid,
        "paper": paper,
        "source": src,
        "source_digest": token,
        "quote": req.quote,
        "offset": offset,
        "context": body[max(0, offset - 240) : offset + len(req.quote) + 240],
        "note": req.note,
        "pdf_sha256": sha,
    }
    fp = digest(store.dump(record))
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        included(c)
        c.execute(
            """INSERT INTO review_evidence(topic,paper,fingerprint,record) VALUES(?,?,?,?)
                 ON CONFLICT(topic,paper,fingerprint) DO UPDATE SET active=1""",
            (tid, pid, fp, store.dump(record)),
        )
        return c.execute(
            "SELECT id FROM review_evidence WHERE topic=? AND paper=? AND fingerprint=?",
            (tid, pid, fp),
        ).fetchone()[0]
