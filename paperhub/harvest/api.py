import json
import time
from datetime import date

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field

from . import store
from .store import Request


class Schedule(BaseModel):
    request: Request
    hours: int = Field(default=24, ge=1, le=720)


def mount(app, db):
    store.init(db)
    from . import conference_api, conferences

    conference_api.mount(app, db)
    from paperhub.supervise import supervise

    supervise(app, db, "paperhub.harvest.worker")

    @app.post("/v1/harvest/jobs", status_code=202)
    def submit(request: Request):
        try:
            return {"job_id": store.submit(db, request)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/v1/harvest/jobs")
    def runs(limit: int = Query(30, ge=1, le=200), offset: int = Query(0, ge=0)):
        return {"items": store.jobs(db, limit=limit, offset=offset)}

    @app.get("/v1/harvest/jobs/{jid}")
    def detail(
        jid: int,
        state: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        runs = store.jobs(db, jid)
        if not runs:
            raise HTTPException(404, "任务不存在")
        with db.connect() as c:
            args = (jid, state, state)
            total = c.execute(
                "SELECT count(*) FROM harvest_items WHERE job=? AND (? IS NULL OR state=?)",
                args,
            ).fetchone()[0]
            rows = c.execute(
                """SELECT key,title,state,pdf,action,paper_id,error FROM harvest_items
                              WHERE job=? AND (? IS NULL OR state=?) ORDER BY key LIMIT ? OFFSET ?""",
                (*args, limit, offset),
            )
            return {**runs[0], "items": [dict(r) for r in rows], "total": total}

    @app.post("/v1/harvest/jobs/{jid}/retry", status_code=202)
    def retry(jid: int):
        try:
            store.retry(db, jid)
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return {"job_id": jid}

    @app.get("/v1/harvest/coverage/arxiv")
    def coverage(category: str, first: date, last: date):
        if first > last:
            raise HTTPException(422, "结束日期早于开始日期")
        return store.arxiv_coverage(db, category, first, last)

    @app.get("/v1/harvest/seeds")
    def seeds(
        scope: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ):
        with db.connect() as c:
            total = c.execute(
                "SELECT count(*) FROM zotero_seeds WHERE (? IS NULL OR scope=?)",
                (scope, scope),
            ).fetchone()[0]
            rows = c.execute(
                """SELECT s.*,p.title FROM zotero_seeds s JOIN papers p ON p.id=s.paper_id
                 WHERE (? IS NULL OR scope=?) ORDER BY date_added DESC,scope,key LIMIT ? OFFSET ?""",
                (scope, scope, limit, offset),
            )
            return {"total": total, "items": [dict(r) for r in rows]}

    @app.post("/v1/harvest/schedules", status_code=201)
    def add(data: Schedule):
        with db.connect() as c:
            params = data.request.params()
            if data.request.source == "conference":
                try:
                    params = conferences.resolve(c, params)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            sid = c.execute(
                "INSERT INTO harvest_schedules(params,hours,next_due) VALUES(?,?,?)",
                (json.dumps(params), data.hours, int(time.time())),
            ).lastrowid
        return {"id": sid}

    @app.get("/v1/harvest/schedules")
    def schedules():
        with db.connect() as c:
            return {
                "items": [
                    {**dict(r), "params": json.loads(r["params"])}
                    for r in c.execute("SELECT * FROM harvest_schedules ORDER BY id")
                ]
            }

    @app.delete("/v1/harvest/schedules/{sid}")
    def remove(sid: int):
        with db.connect() as c:
            if not c.execute(
                "DELETE FROM harvest_schedules WHERE id=?", (sid,)
            ).rowcount:
                raise HTTPException(404, "计划不存在")
        return {"id": sid}
