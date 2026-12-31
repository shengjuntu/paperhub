"""Workspace-scoped settings, folder navigation and original download evidence."""

import json
from pathlib import Path
import socket
from tempfile import TemporaryFile

from fastapi import HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, ConfigDict

from litreview_runtime.local_scan import scan_one
from paperhub.harvest import store, sources
from . import catalog, files, evidence, incremental


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field("", max_length=140)
    root: str = Field(min_length=1, max_length=4096)
    device: str = Field("", max_length=140)
    recursive: bool = True
    auto_index: bool = True
    minutes: int = Field(0, ge=0, le=43200)
    history: str = Field("", max_length=4096)
    excluded: list[str] = Field(default_factory=list, max_length=256)


def mount(app, db):
    prefix = "/v1/vault"

    def sync(req, job):
        root = catalog.validate_root(db, req.root)
        with db.connect() as c:
            p = catalog.register(
                c, dict(source="local", root=root, recursive=req.recursive, prepare_index=False)
            )
            c.execute("INSERT INTO vault_runs VALUES(?,?)", (job, p["source_id"]))
        counts = dict(
            seen=0, inserted_files=0, updated_files=0, inserted_papers=0, updated_papers=0, skipped=0
        )
        scan = incremental.Scan(db, p)
        counts["skipped_pdf"] = 0
        info = {}
        for key, _, raw in sources.discover(p, info):
            if req.limit and counts["seen"] >= req.limit:
                break
            counts["seen"] += 1
            path = Path(raw["path"])
            try:
                if path.suffix.lower() == ".pdf":
                    if scan.hit(path) is not None:
                        counts["skipped_pdf"] += 1
                        continue
                    _, fid, action = files.record(db, path, p, job)
                    new = action == "inserted"
                    fresh = action != "unchanged"
                else:
                    _, new, fresh = scan_one(db, path, req.hash_files)
                counts["inserted_papers" if new else "updated_papers"] += 1
                counts["inserted_files" if fresh else "updated_files"] += 1
            except (ValueError, OSError):
                counts["skipped"] += 1
        with db.connect() as c:
            scan.finish(c)
            for d in info.get("directories", ()):
                catalog.ensure_dir(c, p["source_id"], d)
        catalog.manifest(db, job)
        return counts

    app.state.scan_managed = sync

    def source(c, sid):
        row = c.execute("SELECT * FROM vault_sources WHERE id=?", (sid,)).fetchone()
        if not row:
            raise HTTPException(404, "来源不存在")
        return row

    def edit(req, sid=None):
        try:
            data = req.model_dump()
            data["root"] = catalog.validate_root(db, req.root)
            if req.history:
                data["history"] = str(Path(req.history.strip('"')).expanduser().resolve())
                evidence.browser_records(data["history"], data["root"])
            with db.connect() as c:
                c.execute("BEGIN IMMEDIATE")
                if sid is not None:
                    source(c, sid)
                    busy = c.execute(
                        """SELECT 1 FROM vault_runs v JOIN jobs j ON v.job=j.id WHERE v.source=?
                                    AND j.status IN ('running','pending')""",
                        (sid,),
                    ).fetchone()
                    if busy:
                        raise HTTPException(409, "该目录有未完成的扫描，完成后可编辑")
                return {"id": catalog.save(c, **data, sid=sid)}
        except (OSError, ValueError) as e:
            raise HTTPException(422, str(e)) from e

    @app.post(prefix + "/sources", status_code=201)
    def create(req: Source):
        return edit(req)

    @app.put(prefix + "/sources/{sid}")
    def update(sid: int, req: Source):
        return edit(req, sid)

    @app.post(prefix + "/sources/{sid}/enabled")
    def enable(sid: int, enabled: bool):
        with db.connect() as c:
            source(c, sid)
            c.execute("UPDATE vault_sources SET enabled=? WHERE id=?", (enabled, sid))
        return {"enabled": enabled}

    @app.post(prefix + "/scan", status_code=202)
    def scan(sid: int | None = None, full: bool = False):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            rows = (
                [source(c, sid)]
                if sid is not None
                else c.execute("SELECT * FROM vault_sources WHERE enabled ORDER BY id").fetchall()
            )
            ids = []
            for r in rows:
                if r["enabled"]:
                    params = catalog.params(r)
                    if full:
                        params["full"] = True
                    ids.append(store.enqueue(c, params))
            if not ids:
                raise HTTPException(409, "没有启用的来源目录")
        return {"jobs": ids}

    @app.post(prefix + "/adopt", status_code=202)
    def adopt():
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            return {"job_id": store.enqueue(c, dict(source="adopt"))}

    @app.get(prefix + "/sources")
    def listing():
        with db.connect() as c:
            c.execute("BEGIN")
            rows = c.execute("""SELECT s.*,coalesce(e.n,0) locations,coalesce(e.unique_count,0) documents,
                 j.status,j.id job,j.error_msg,j.finished_at,
                 json_extract(j.result_json,'$.skipped_pdf') skipped_pdf,
                 json_extract(j.result_json,'$.checked_pdf') checked_pdf,
                 json_extract(j.result_json,'$.full') full_scan
                 FROM vault_sources s LEFT JOIN
                 (SELECT source,count(*) n,count(distinct sha) unique_count FROM vault_events WHERE current=1 GROUP BY source) e
                 ON e.source=s.id LEFT JOIN jobs j ON j.id=(SELECT max(job) FROM vault_runs WHERE source=s.id)
                 ORDER BY s.id""").fetchall()
            stats = dict(
                c.execute("""SELECT (SELECT count(*) FROM vault_blobs) documents,
                     (SELECT coalesce(sum(size),0) FROM vault_blobs) bytes,
                     (SELECT count(*) FROM vault_events WHERE current=1) locations,
                     (SELECT count(DISTINCT sha) FROM time_evidence WHERE method IN ('hash','paperhub')) confirmed,
                     (SELECT count(*) FROM paper_files WHERE file_type='pdf' AND managed_rel IS NULL) pending""").fetchone()
            )
            running = [
                dict(r)
                for r in c.execute("""SELECT j.id,j.kind,j.status,
                (SELECT count(*) FROM harvest_items h WHERE h.job=j.id) total,
                (SELECT count(*) FROM harvest_items h WHERE h.job=j.id AND h.state!='pending') done
                FROM jobs j WHERE j.kind in ('collect_local','collect_adopt','search_build','cluster_rebuild')
                AND j.status IN ('running','pending') ORDER BY j.id LIMIT 15""")
            ]
            last = c.execute(
                "SELECT id,status,error_msg FROM jobs WHERE kind='collect_adopt' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return dict(
            items=[{**dict(r), "excluded": json.loads(r["excluded"])} for r in rows],
            stats=stats,
            device=socket.gethostname(),
            running=running,
            storage=str(db.path.resolve().parent / "raw" / "pdf"),
            adopt=dict(last) if last else None,
        )

    @app.get(prefix + "/browse")
    def browse(
        sid: int | None = None,
        folder: str | None = Query(None, max_length=4096),
        page: int = Query(1, ge=1),
        paper: int | None = None,
        q: str = Query("", max_length=200),
        versions: bool = False,
    ):
        with db.connect() as c:
            c.execute("BEGIN")
            where = [] if versions else ["e.current=1"]
            args = []
            dirs = []
            if sid is not None:
                source(c, sid)
                where.append("e.source=?")
                args.append(sid)
                if folder is not None:
                    rec = c.execute(
                        "SELECT id FROM vault_dirs WHERE source=? AND rel=?", (sid, folder)
                    ).fetchone()
                    if not rec:
                        raise HTTPException(404, "找不到原目录")
                    where.append("e.folder=?")
                    args.append(rec[0])
                    dirs = [
                        dict(r)
                        for r in c.execute(
                            """SELECT d.name,d.rel,
                          (SELECT count(*) FROM vault_events e WHERE e.folder=d.id AND e.current=1) files
                          FROM vault_dirs d WHERE source=? AND parent=? ORDER BY name COLLATE NOCASE""",
                            (sid, folder),
                        )
                    ]
            if paper is not None:
                where.append("e.paper_id=?")
                args.append(paper)
            if q:
                where.append("instr(lower(e.rel||' '||p.title||' '||e.original),lower(?))>0")
                args.append(q.strip())
            part = (
                " FROM vault_events e JOIN papers p ON p.id=e.paper_id LEFT JOIN vault_sources s ON s.id=e.source JOIN vault_blobs b ON b.sha=e.sha WHERE "
                + (" AND ".join(where) or "1")
            )
            count = c.execute("SELECT count(*)" + part, args).fetchone()[0]
            items = []
            for r in c.execute(
                """SELECT e.*,b.size,b.meta,b.rel storage_path,p.title,s.name source_name,
                (SELECT count(*) FROM vault_events v WHERE v.sha=e.sha AND v.current=1) copies"""
                + part
                + " ORDER BY e.id DESC LIMIT 30 OFFSET ?",
                (*args, (page - 1) * 30),
            ):
                row = dict(r)
                for key in ("meta", "evidence"):
                    row[key] = json.loads(row[key])
                row["first_confirmed"] = c.execute("""SELECT min(d.completed)
                    FROM time_evidence t JOIN download_events d ON d.id=t.event
                    WHERE t.sha=? AND t.method IN ('hash','paperhub')""", (row["sha"],)).fetchone()[0]
                items.append(row)
            return dict(total=count, page=page, items=items, directories=dirs)

    @app.get(prefix + "/events/{event_id}/pdf")
    def pdf(event_id: int):
        with db.connect() as c:
            row = c.execute("SELECT sha FROM vault_events WHERE id=?", (event_id,)).fetchone()
        if row:
            f = Path(db.disk_path(None, files.relative(row[0])))
            if f.is_file():
                return FileResponse(
                    f, media_type="application/pdf", headers={"Content-Disposition": "inline"}
                )
        raise HTTPException(404, "未找到此托管版本，请检查备份")

    @app.get(prefix + "/manifest")
    def export():
        def lines():
            with TemporaryFile(mode="w+", encoding="utf8") as f:
                with db.connect() as c:
                    c.execute("BEGIN")
                    catalog.export_records(c, f)
                f.seek(0)
                yield from f

        return StreamingResponse(
            lines(),
            media_type="application/x-ndjson",
            headers={"Content-Disposition": "attachment; filename=paperhub-provenance.jsonl"},
        )
