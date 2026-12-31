"""Conference management routes. A preview never writes paper or job records."""

import sqlite3
from itertools import islice
from typing import Literal

from fastapi import HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from . import conferences as conf
from . import lists, sources, store


def mount(app, db):
    base = "/v1/harvest/conferences"

    @app.get(base)
    def dashboard():
        with db.connect() as c:
            return {"venues": conf.venues(c), "editions": conf.editions(c)}

    @app.post(base + "/venues", status_code=201)
    def add_venue(data: conf.Venue):
        if data.name.casefold() in conf.BUILTINS or (
            data.platform == "acl" and data.code in ("acl", "naacl", "emnlp")
        ):
            raise HTTPException(409, "已有同名会议或内置来源")
        with db.connect() as c:
            try:
                c.execute(
                    "INSERT INTO conference_sources VALUES(?,?,?,?)",
                    (data.slug, data.name, data.platform, data.code),
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "会议名称或平台标识已存在") from exc
        return {"slug": data.slug, **data.model_dump()}

    @app.post(base + "/preview")
    def preview(request: store.Request):
        if request.source != "conference":
            raise HTTPException(422, "请选择会议")
        try:
            with db.connect() as c:
                p = conf.resolve(c, request.params())
            stream = sources.discover(p, {})
            try:
                sample = [
                    {
                        "title": title,
                        "pdf_url": raw.get("pdf_url"),
                        "error": raw.get("error"),
                    }
                    for _, title, raw in islice(stream, 10)
                ]
            finally:
                if hasattr(stream, "close"):
                    stream.close()
            if not sample:
                raise ValueError("没有找到论文，请核对会议标识、年份和录用筛选")
            return {"sample": sample}
        except Exception as exc:
            raise HTTPException(422, f"会议预览失败 · {exc}") from exc

    @app.post(base + "/import")
    async def import_papers(
        request: Request,
        fmt: str = Query(max_length=10),
        name: str = Query(min_length=1, max_length=80),
        year: int = Query(ge=1950, le=2200),
        download_pdf: bool = False,
        confirm: str = "",
    ):
        name = name.strip()
        if not name:
            raise HTTPException(422, "请输入会议名称")
        if (
            request.headers.get("content-type", "").split(";")[0]
            != "application/octet-stream"
        ):
            raise HTTPException(415, "请上传清单文件")
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > lists.MAX_BYTES:
                raise HTTPException(413, "清单超过 16 MB")
            data.extend(chunk)
        try:
            items, summary = await run_in_threadpool(
                lists.parse, bytes(data), fmt, year
            )
            if not confirm:
                return summary
            if summary["errors"] or confirm != summary["digest"]:
                raise ValueError("请修正错误并重新预览清单")
            return await run_in_threadpool(
                conf.import_list, db, name, year, items, download_pdf, confirm
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get(base + "/{jid}")
    def report(
        jid: int,
        session: str = "",
        mode: Literal["all", "failed", "missing", "ready", "no_url", "pending"] = "all",
        offset: int = Query(0, ge=0),
        limit: int = Query(30, ge=1, le=100),
    ):
        try:
            with db.connect() as c:
                c.execute("BEGIN")
                return conf.report(c, jid, session, mode, offset, limit)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post(base + "/{jid}/{command}", status_code=202)
    def control(
        jid: int, command: Literal["pause", "resume", "repair"], session: str = ""
    ):
        try:
            conf.control(db, jid, command, session)
            return {"job_id": jid}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
