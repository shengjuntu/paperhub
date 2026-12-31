"""Evidence-first topic review endpoints."""

import json
from typing import Literal
from uuid import UUID

from fastapi import Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from litreview_runtime.db import utc_now
from pydantic import BaseModel, Field

from paperhub.discovery.rank import seeds

from . import evidence, generate, report, store


class Scope(BaseModel):
    question: str = Field(max_length=4000)


class Decision(BaseModel):
    choice: Literal["keep", "skip", "pending"]
    reason: str = Field(default="", max_length=1000)
    origin: Literal["手选", "种子", "聚类"] = "手选"


class Candidates(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    origin: str = Field(min_length=1, max_length=180)


class Capture(BaseModel):
    key: str = Field(max_length=100)
    token: str = Field(min_length=64, max_length=64)
    quote: str = Field(min_length=1, max_length=3000)
    offset: int | None = Field(default=None, ge=0)
    note: str = Field(default="", max_length=1500)


class Run(BaseModel):
    engine: Literal["extractive", "llm"] = "extractive"
    request_key: UUID


class Guard(BaseModel):
    etag: str


class Support(BaseModel):
    id: int
    quote: str = Field(min_length=1, max_length=3000)


class Claim(BaseModel):
    text: str = Field(min_length=1, max_length=5000)
    supports: list[Support] = Field(min_length=1)


class Edit(Guard):
    claims: list[Claim]
    gaps: list[str]


def mount(app, db, cfg):
    store.init(db)
    root = "/v1/reviews/topics/{tid}"

    @app.exception_handler(store.Missing)
    async def missing(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(store.Conflict)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get(root)
    def overview(tid: int):
        with db.connect() as c:
            c.execute("BEGIN")
            t = store.topic(c, tid)
            return {
                "id": tid,
                "name": t["name"],
                "question": store.question(c, tid),
                "papers": store.selections(c, tid),
                "evidence": store.evidence(c, tid),
                "versions": [
                    store.status(r)
                    for r in c.execute(
                        """SELECT v.num,v.job,v.published,v.created,j.status,j.error_msg FROM review_versions v
                      JOIN jobs j ON j.id=v.job WHERE topic=? ORDER BY num DESC""",
                        (tid,),
                    )
                ],
                "llm_enabled": bool((cfg.get("llm") or {}).get("enabled")),
            }

    @app.get(root + "/seeds")
    def seed_list(tid: int):
        with db.connect() as c:
            return {
                "items": [
                    {"id": s["id"], "title": s["title"]}
                    for s in seeds(c, json.loads(store.topic(c, tid)["config"]))
                    if s["id"] > 0
                ]
            }

    @app.put(root + "/scope")
    def scope(tid: int, r: Scope):
        with db.connect() as c:
            store.topic(c, tid)
            c.execute(
                "INSERT OR REPLACE INTO review_scope VALUES(?,?)",
                (tid, r.question.strip()),
            )
        return {"ok": True}

    @app.post(root + "/candidates")
    def candidates(tid: int, r: Candidates):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            store.topic(c, tid)
            existing = {p["id"] for p in store.selections(c, tid)}
            new = sorted(set(r.paper_ids) - existing)
            for pid in new:
                store.decide(c, tid, pid, "pending", "", r.origin.strip())
            return {"added": len(new), "existing": len(set(r.paper_ids)) - len(new)}

    @app.put(root + "/papers/{pid}")
    def decide(tid: int, pid: int, r: Decision):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            store.decide(c, tid, pid, r.choice, r.reason, r.origin)
        return {"choice": r.choice}

    @app.get(root + "/papers/{pid}/history")
    def history(tid: int, pid: int):
        with db.connect() as c:
            rows = [
                dict(r)
                for r in c.execute(
                    "SELECT choice,reason,origin,created FROM review_history WHERE topic=? AND paper=? ORDER BY id DESC",
                    (tid, pid),
                )
            ]
            if not rows:
                prior = c.execute(
                    "SELECT choice,updated FROM radar_feedback WHERE topic=? AND paper_id=?",
                    (tid, pid),
                ).fetchone()
                if prior:
                    rows.append(
                        {
                            "choice": prior[0],
                            "origin": "雷达",
                            "reason": "",
                            "created": prior[1],
                        }
                    )
            return {"items": rows}

    @app.get("/v1/reviews/papers/{pid}/sources")
    def source(pid: int, key: str | None = None):
        return (
            evidence.sources(db, cfg, pid, key)
            if key
            else {"items": evidence.sources(db, cfg, pid)}
        )

    @app.post(root + "/papers/{pid}/evidence", status_code=201)
    def capture(tid: int, pid: int, r: Capture):
        return {"id": evidence.capture(db, cfg, tid, pid, r)}

    @app.delete(root + "/evidence/{eid}")
    def withdraw(tid: int, eid: int):
        with db.connect() as c:
            if not c.execute(
                "UPDATE review_evidence SET active=0 WHERE id=? AND topic=?", (eid, tid)
            ).rowcount:
                raise store.Missing("证据不存在")
        return {"ok": True}

    @app.post(root + "/versions", status_code=202)
    def run(tid: int, r: Run):
        return store.submit(db, tid, str(r.request_key), r.engine, cfg)

    ver = root + "/versions/{num}"

    @app.get(ver)
    def get(tid: int, num: int):
        with db.connect() as c:
            return report.read(store.version(c, tid, num))

    def mutable(c, tid, num, etag):
        v = report.read(store.version(c, tid, num))
        if v["published"] or not v["body"] or v["etag"] != etag:
            raise store.Conflict("草稿已发布、未就绪或有新修改，请刷新")
        return v

    @app.put(ver)
    def edit(tid: int, num: int, r: Edit):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            v = mutable(c, tid, num, r.etag)
            allowed = {e["id"]: [e["quote"]] for e in v["input"]["evidence"]}
            body = generate.validated(r.model_dump(), allowed)
            if len(body["claims"]) != len(r.claims):
                raise store.Conflict("修订的结论须引用此版本证据中的逐字原文")
            c.execute(
                "UPDATE review_versions SET body=? WHERE topic=? AND num=?",
                (store.dump(body), tid, num),
            )
        return get(tid, num)

    @app.post(ver + "/publish")
    def release(tid: int, num: int, r: Guard):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = store.version(c, tid, num)
            if row["published"] and report.read(row)["etag"] == r.etag:
                return store.status(row)
            v = mutable(c, tid, num, r.etag)
            if not v["body"]["claims"]:
                raise store.Conflict("请先补充有引文的结论")
            c.execute(
                "UPDATE review_versions SET published=? WHERE topic=? AND num=?",
                (utc_now(), tid, num),
            )
            return store.status(store.version(c, tid, num))

    @app.get(ver + "/compare")
    def compare(tid: int, num: int, base: int = Query(ge=1)):
        with db.connect() as c:
            c.execute("BEGIN")
            return report.diff(
                report.read(store.version(c, tid, base)),
                report.read(store.version(c, tid, num)),
            )

    @app.get(ver + "/evidence/{eid}")
    def record(tid: int, num: int, eid: int):
        for e in get(tid, num)["input"]["evidence"]:
            if e["id"] == eid:
                return e
        raise store.Missing("该版本未收录此证据")

    @app.get(ver + "/evidence/{eid}/pdf")
    def pdf(tid: int, num: int, eid: int):
        sha = record(tid, num, eid)["pdf_sha256"]
        file = evidence.pdf_dir(db) / (str(sha) + ".pdf")
        if not sha or not file.is_file():
            raise store.Missing("此引文仅有冻结原文或 PDF 副本不可用")
        return FileResponse(file, media_type="application/pdf")

    @app.get(ver + "/report.{fmt}")
    def export(tid: int, num: int, fmt: Literal["md", "jsonl"]):
        v = get(tid, num)
        return PlainTextResponse(
            report.markdown(v) if fmt == "md" else report.jsonl(v),
            media_type="text/markdown" if fmt == "md" else "application/x-ndjson",
            headers={
                "Content-Disposition": f'attachment; filename="topic-{tid}-v{num}.{fmt}"'
            },
        )
