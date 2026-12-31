"""Apply one discovered record, preserving existing paper identities and richer metadata."""

import hashlib
from datetime import datetime, timezone
from paperhub.vault import files, evidence
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from confgrab.downloader import download_with_resume
from confgrab.fetch import FetchClient
from litreview_runtime.db import utc_now
from litreview_runtime.local_scan import scan_one
from litreview_runtime.models import Paper

from .sources import adapter_for
from .pdf import valid_pdf

ARXIV = re.compile(
    r"(?:(?:https?://arxiv\.org/(?:abs|pdf)/)|arxiv:\s*)?((?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7}))(v\d+)?(?:\.pdf)?",
    re.I,
)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def origin(p):
    if p["source"] == "zotero":
        return "zotero:" + p["library_type"] + "/" + p["library_id"]
    if p["source"] == "conference":
        return "confgrab:" + p["venue"]
    return p["source"]


def as_paper(p, key, raw):
    src = p["source"]
    if src == "arxiv":
        return Paper(**raw)
    if src == "conference":
        data = raw
        title, authors, abstract = (
            data.get("title"),
            data.get("authors"),
            data.get("abstract"),
        )
        doi = data.get("doi")
        sid = f"confgrab:{data['venue']}:{key}"
        source = "confgrab"
        arxiv = data.get("arxiv_id")
        url = data.get("html_url")
        date = None
    else:
        data = raw["data"]
        title, abstract = data.get("title"), data.get("abstractNote")
        authors = [
            (
                a.get("name")
                or " ".join(filter(None, [a.get("firstName"), a.get("lastName")]))
            ).strip()
            for a in data.get("creators", [])
            if a.get("creatorType") == "author"
        ]
        source, sid = origin(p), key
        doi = data.get("DOI")
        url = data.get("url")
        arxiv = data.get("archiveID") or url
        date = (
            data.get("date")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", data.get("date") or "")
            else None
        )
    if not str(title or "").strip():
        raise ValueError("来源记录缺少论文标题")
    version = ""
    if m := ARXIV.fullmatch(str(arxiv or "").strip()):
        source, sid, version = "arxiv", m[1], m[2] or ""
    return Paper(
        source=source,
        source_id=sid,
        version=version,
        title=title,
        abstract=abstract or "",
        authors=authors or [],
        primary_category=None,
        categories=[],
        published_at=date,
        updated_at=None,
        pdf_url=data.get("pdf_url"),
        html_url=url,
        doi=doi or None,
        raw=raw,
    )


def persist_meta(db, job, p, key, raw):

    paper = as_paper(p, key, raw)
    owner = origin(p)
    clean = {k: v for k, v in raw.items() if k not in ("crawl_ts", "status")}
    digest = fingerprint(clean)
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        ref = c.execute(
            "SELECT * FROM harvest_refs WHERE origin=? AND key=?", (owner, key)
        ).fetchone()
        if ref and ref["snapshot_job"] and ref["snapshot_job"] > job:
            # A retry of an older batch must not roll back metadata or a newer PDF.
            c.execute(
                "UPDATE harvest_items SET paper_id=?,action='superseded' WHERE job=? AND key=?",
                (ref["paper_id"], job, key),
            )
            latest = c.execute(
                "SELECT payload FROM harvest_items WHERE job=? AND key=?",
                (ref["snapshot_job"], key),
            ).fetchone()
            return (
                ref["paper_id"],
                as_paper(p, key, json.loads(latest["payload"])),
                "superseded",
            )
        existing = c.execute(
            "SELECT * FROM papers WHERE source=? AND source_id=?",
            (paper.source, paper.source_id),
        ).fetchone()
        if existing is None and ref:
            existing = c.execute(
                "SELECT * FROM papers WHERE id=?", (ref["paper_id"],)
            ).fetchone()
        if existing is None and p["source"] == "conference":
            existing = c.execute(
                "SELECT * FROM papers WHERE source='confgrab' AND source_id=?",
                (f"confgrab:{raw['venue']}:{key}",),
            ).fetchone()
        if existing is None and paper.doi:
            matches = c.execute(
                "SELECT * FROM papers WHERE doi=? COLLATE NOCASE LIMIT 2", (paper.doi,)
            ).fetchall()
            existing = matches[0] if len(matches) == 1 else None
        if ref and existing and existing["id"] != ref["paper_id"]:
            raise ValueError("新来源标识与已有论文关联冲突")
        if existing is None:
            pid, _ = db.write_paper(c, paper)
            action = "inserted"
        else:
            pid = existing["id"]
            action = "unchanged" if ref and ref["fingerprint"] == digest else "updated"
            if action != "unchanged":
                if p["source"] == "arxiv":
                    # Upgrade a matching DOI or filename-only record without changing its stable ID.
                    c.execute(
                        "UPDATE papers SET source='arxiv',source_id=? WHERE id=?",
                        (paper.source_id, pid),
                    )
                    db.write_paper(c, paper)
                elif (
                    existing["source"] in ("confgrab", owner)
                    and existing["source_id"] == paper.source_id
                ):
                    for field in (
                        "abstract",
                        "doi",
                        "pdf_url",
                        "html_url",
                        "published_at",
                    ):
                        if not getattr(paper, field):
                            setattr(paper, field, existing[field])
                    if not paper.authors:
                        paper.authors = json.loads(existing["authors_json"])
                    db.write_paper(c, paper)
                else:
                    c.execute(
                        """UPDATE papers SET abstract=COALESCE(NULLIF(abstract,''),?),
                        doi=COALESCE(NULLIF(doi,''),?),pdf_url=COALESCE(pdf_url,?),
                        authors_json=CASE WHEN authors_json='[]' THEN ? ELSE authors_json END
                        WHERE id=?""",
                        (
                            paper.abstract,
                            paper.doi,
                            paper.pdf_url,
                            json.dumps(paper.authors),
                            pid,
                        ),
                    )
        c.execute(
            """INSERT INTO harvest_refs(origin,key,paper_id,fingerprint,snapshot_job) VALUES(?,?,?,?,?)
          ON CONFLICT(origin,key) DO UPDATE SET paper_id=excluded.paper_id,fingerprint=excluded.fingerprint,snapshot_job=excluded.snapshot_job""",
            (owner, key, pid, digest, job),
        )
        c.execute(
            "UPDATE harvest_items SET paper_id=?,action=COALESCE(action,?),recorded_at=COALESCE(recorded_at,?) WHERE job=? AND key=?",
            (pid, action, utc_now(), job, key),
        )
        if owner == "confgrab:interspeech":
            from paperhub.inbox import record

            record(c, key, pid, raw)
    return pid, paper, action


def process(db, job, p, row):
    raw = json.loads(row["payload"])
    key = row["key"]
    if p["source"] == "adopt":
        return files.adopt(db, job, row)
    if p["source"] == "inbox_pdf":
        from paperhub.inbox import ready_file

        pid = row["paper_id"]
        with db.connect() as c:
            if ready_file(c, pid):
                return pid, "unchanged", "ready"
            latest = c.execute(
                "SELECT pdf_url FROM inbox_conference WHERE key=? AND year=? AND paper=?",
                (key, p["year"], pid),
            ).fetchone()
        if not latest or not latest[0]:
            raise ValueError("会议题录已变更，找不到 PDF 链接")
        from .pdf import archive_url

        url = archive_url(latest[0], p["year"], ".pdf")
        version = fingerprint([url, db.get_paper_by_id(pid)["version"] or ""])
        return download_pdf(
            db,
            pid,
            "confgrab:interspeech",
            key,
            version,
            url,
            "conference",
            check_pdf=True,
            job=job,
        )
    if p["source"] == "local":
        path = Path(raw["path"])
        if path.suffix.lower() == ".pdf":
            pid, _, action = files.record(db, path, p, job)
            return pid, action, "local"
        st = path.stat()
        digest = fingerprint([st.st_mtime_ns, st.st_size, p["hash_files"]])
        with db.connect() as c:
            ref = c.execute(
                """SELECT r.*,f.path FROM harvest_refs r JOIN paper_files f ON f.id=r.file_id
                                WHERE r.origin='local' AND r.key=?""",
                (key,),
            ).fetchone()
        if ref and ref["fingerprint"] == digest and ref["path"] == key:
            return ref["paper_id"], "unchanged", "local"
        pid, inserted, _ = scan_one(db, path, p["hash_files"])
        with db.connect() as c:
            fid = c.execute(
                "SELECT id FROM paper_files WHERE path=?", (str(path.resolve()),)
            ).fetchone()[0]
            c.execute(
                """INSERT INTO harvest_refs(origin,key,paper_id,file_id,fingerprint) VALUES('local',?,?,?,?)
              ON CONFLICT(origin,key) DO UPDATE SET paper_id=excluded.paper_id,file_id=excluded.file_id,
              fingerprint=excluded.fingerprint""",
                (key, pid, fid, digest),
            )
        return pid, "inserted" if inserted else "updated", "local"

    if p["source"] == "conference" and raw.get("status") == "failed":
        if p["venue"] not in ("acl", "emnlp", "naacl") and p.get("platform") != "acl":
            raise ValueError(raw.get("error") or "会议题录获取失败")
        client = FetchClient()
        try:
            raw = adapter_for(p, client)._parse_paper_detail(raw["html_url"]).to_dict()
            if raw["year"] != p["year"]:
                return None, "out_of_scope", "not_requested"
            with db.connect() as c:
                c.execute(
                    "UPDATE harvest_items SET title=?,payload=?,has_link=? WHERE job=? AND key=?",
                    (
                        raw["title"],
                        json.dumps(raw, ensure_ascii=False),
                        bool(raw.get("pdf_url")),
                        job,
                        key,
                    ),
                )
        finally:
            client.session.close()
    pid, paper, action = persist_meta(db, job, p, key, raw)
    if p["source"] == "zotero":
        return pid, None, "not_requested"
    version = fingerprint([paper.pdf_url, paper.version])
    with db.connect() as c:
        f = c.execute(
            """SELECT f.* FROM harvest_refs r JOIN paper_files f ON f.id=r.file_id
                   WHERE r.origin=? AND r.key=? AND r.file_version=?""",
            (origin(p), key, version),
        ).fetchone()
    if f:
        cached = Path(db.disk_path(f["path"], f["managed_rel"]))
    conference = p["source"] == "conference"
    if f and (
        valid_pdf(cached, f["size_bytes"])
        if conference
        else cached.is_file() and cached.stat().st_size == f["size_bytes"]
    ):
        if conference:
            with db.connect() as c:
                c.execute(
                    "UPDATE harvest_items SET vault_file=? WHERE job=? AND key=?",
                    (f["id"], job, key),
                )
        return pid, None, "ready"
    if not p["download_pdf"]:
        return pid, None, "not_requested"
    if not paper.pdf_url:
        return pid, None, "no_url"
    if urlsplit(paper.pdf_url).scheme not in ("http", "https"):
        raise ValueError("不支持的全文链接")
    return download_pdf(
        db,
        pid,
        origin(p),
        key,
        version,
        paper.pdf_url,
        p["source"],
        job=job,
        check_pdf=conference,
        title=paper.title if conference else None,
        imported=p.get("platform") == "list",
    )


def download_pdf(
    db,
    pid,
    owner,
    key,
    version,
    url,
    source,
    check_pdf=False,
    job=None,
    title=None,
    imported=False,
):
    location = (
        db.path.resolve().parent
        / "raw"
        / "staging"
        / source
        / fingerprint([owner, key, version])
    )
    target = location / "paper.pdf"
    started = evidence.iso(datetime.now(timezone.utc))
    client = FetchClient()
    try:
        if imported:
            from .lists import PublicAdapter

            client.session.trust_env = False
            for scheme in ("http://", "https://"):
                client.session.mount(scheme, PublicAdapter())
        if title:
            from .conferences import checkpoint, transfer

            client.progress = transfer(db, job, key, title)
            checkpoint(
                db,
                job,
                dict(
                    phase="download",
                    key=key,
                    title=title,
                    received=0,
                    expected=None,
                    speed=0,
                ),
            )
        dl = download_with_resume(client, url, str(target))
        completed = evidence.iso(datetime.now(timezone.utc))
    finally:
        client.session.close()
    if check_pdf:
        if not valid_pdf(dl.path, dl.nbytes):
            Path(dl.path).unlink(missing_ok=True)
            raise ValueError("PDF 内容不完整，请重试")
    remote = dict(
        sha=dl.sha256,
        key=key,
        owner=owner,
        version=version,
        url=evidence.clean_url(url),
        download_started_at=started,
        downloaded_at=completed,
    )
    files.record(db, Path(dl.path), dict(source=source), job, pid=pid, remote=remote)
    Path(dl.path).unlink(missing_ok=True)
    return pid, None, "ready"
