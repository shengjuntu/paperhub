import json
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import Query
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field, model_validator

from paperhub.reviews.generate import model_identity
from paperhub.reviews.store import Missing
from paperhub.supervise import supervise

from . import assets, corpus, datasets, store


class Key(BaseModel):
    request_key: UUID


class Freeze(Key):
    name: str = Field(min_length=1, max_length=160)
    source: Literal["ids", "topic", "search", "cluster", "fulltext"]
    topic: int | None = None
    cluster: int | None = None
    query: str = ""
    paper_ids: list[int] = Field(default_factory=list, max_length=500)
    limit: int = Field(60, ge=1, le=500)
    chunks_per_paper: int = Field(8, ge=1, le=100)
    seed: int = 7
    validation_percent: int = Field(10, ge=0, le=80)
    test_percent: int = Field(10, ge=0, le=80)

    @model_validator(mode="after")
    def valid(self):
        if self.validation_percent + self.test_percent >= 100:
            raise ValueError("训练比例必须大于零")
        if (
            (self.source == "ids" and not self.paper_ids)
            or (self.source == "topic" and not self.topic)
            or (self.source == "cluster" and self.cluster is None)
            or (self.source in ("search", "fulltext") and not self.query.strip())
        ):
            raise ValueError("需要填写所选语料来源条件")
        return self


class Selection(BaseModel):
    mode: Literal["ibt", "darwin", "intersection", "union", "legacy"] = "ibt"
    threshold: int = Field(4, ge=1, le=5)
    darwin_job: int | None = None


class Darwin(Key):
    cycles: int = Field(30, ge=1, le=1000)


class Train(Key):
    base_model: str = Field(min_length=1)
    four_bit: bool = False
    steps: int = Field(100, ge=1, le=1000000)
    rank: int = Field(16, ge=1, le=256)
    lr: float = Field(0.0002, gt=0, le=0.1)
    max_length: int = Field(1024, ge=32, le=131072)
    grad_accum: int = Field(4, ge=1, le=128)
    seed: int = 7


class UseModel(Key):
    training_job: int | None = None
    asset: int | None = None
    base_model: str = ""
    limit: int = Field(20, ge=1, le=500)
    max_new_tokens: int = Field(64, ge=1, le=1024)


class Cloud(Key):
    model: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=100)
    epochs: int = Field(1, ge=1, le=20)
    confirm_submission: Literal[True]


class Bind(BaseModel):
    job_id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$", max_length=160)


class Asset(BaseModel):
    kind: Literal["ibt", "survivors", "adapter", "merged", "memory", "cloud_record"]
    label: str = Field(min_length=1, max_length=200)
    path: str = Field(min_length=1)


def mount(app, db, cfg):
    store.init(db)
    supervise(app, db, "paperhub.training.worker")
    root = "/v1/training"

    def queue(kind, r, bid=None, did=None, extra=None):
        params = {
            **r.model_dump(mode="json", exclude={"request_key", "confirm_submission"}),
            "config_path": cfg["config_path"],
            **(extra or {}),
        }
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if did:
                bid = store.dataset(c, did)["batch"]
            store.batch(c, bid)
            return {"id": store.queue(c, kind, bid, did, str(r.request_key), params)}

    @app.get(root)
    def overview():
        with db.connect() as c:
            return {
                "batches": [
                    dict(r)
                    for r in c.execute(
                        "SELECT id,name,created FROM train_batches ORDER BY id DESC"
                    )
                ],
                "datasets": [
                    {**dict(r), "counts": json.loads(r["counts"])}
                    for r in c.execute("""SELECT id,batch,generation,created,
                    json_extract(selection,'$.mode') mode,json_extract(manifest,'$.counts') counts FROM train_datasets ORDER BY id DESC""")
                ],
                "tasks": [
                    dict(r)
                    for r in c.execute("""SELECT t.id,j.kind,j.status,j.progress,j.error_msg,t.batch,t.dataset,json_extract(t.params,'$.generation') generation
                       FROM train_tasks t JOIN jobs j ON j.id=t.id ORDER BY t.id DESC""")
                ],
                "topics": [
                    dict(r)
                    for r in c.execute("SELECT id,name FROM radar_topics ORDER BY name")
                ],
                "llm_enabled": bool((cfg.get("llm") or {}).get("enabled")),
            }

    @app.post(root + "/batches", status_code=201)
    def freeze(r: Freeze):
        return {"id": corpus.freeze(db, cfg, r)}

    @app.get(root + "/batches/{bid}")
    def batch(bid: int):
        with db.connect() as c:
            b = store.batch(c, bid)
            docs = [
                dict(r)
                for r in c.execute(
                    """SELECT paper,group_id,split,json_extract(meta,'$.title') title,
                (SELECT count(*) FROM train_chunks ch WHERE ch.batch=d.batch AND ch.paper=d.paper) chunks
                FROM train_docs d WHERE batch=? ORDER BY paper""",
                    (bid,),
                )
            ]
            return {
                "id": bid,
                "name": b["name"],
                "input": json.loads(b["input"]),
                "papers": docs,
            }

    @app.get(root + "/batches/{bid}/chunks")
    def chunks(
        bid: int, limit: int = Query(30, ge=1, le=200), offset: int = Query(0, ge=0)
    ):
        with db.connect() as c:
            store.batch(c, bid)
            return {
                "items": [
                    dict(r)
                    for r in c.execute(
                        "SELECT id,paper,json_extract(location,'$.label') label,substr(answer,1,140) excerpt FROM train_chunks WHERE batch=? ORDER BY id LIMIT ? OFFSET ?",
                        (bid, limit, offset),
                    )
                ]
            }

    @app.get(root + "/chunks/{cid}")
    def chunk(cid: int):
        with db.connect() as c:
            r = dict(
                store.one(
                    c,
                    """SELECT ch.*,d.split,d.group_id,json_extract(d.meta,'$.title') title
                   FROM train_chunks ch JOIN train_docs d ON d.batch=ch.batch AND d.paper=ch.paper WHERE ch.id=?""",
                    (cid,),
                    "片段不存在",
                )
            )
            return {**r, "location": json.loads(r["location"])}

    @app.get(root + "/chunks/{cid}/pdf")
    def source_pdf(cid: int):
        from paperhub.reviews.evidence import pdf_dir

        sha = chunk(cid)["location"].get("archived_pdf")
        if not sha:
            raise Missing("该片段没有可验证的 PDF 副本")
        path = pdf_dir(db) / (sha + ".pdf")
        if not path.is_file():
            raise Missing("归档副本缺失")
        return FileResponse(path, media_type="application/pdf")

    @app.post(root + "/batches/{bid}/generate", status_code=202)
    def generate(bid: int, r: Key):
        return queue(
            "ibt_generate",
            r,
            bid,
            extra={"teacher": model_identity(cfg), "prompt": "ibt-v1"},
        )

    @app.get(root + "/tasks/{jid}")
    def task(jid: int):
        with db.connect() as c:
            return store.task(c, jid)

    @app.get(root + "/tasks/{jid}/samples")
    def samples(
        jid: int,
        limit: int = Query(30, ge=1, le=200),
        offset: int = Query(0, ge=0),
        darwin_job: int | None = None,
    ):
        with db.connect() as c:
            store.task(c, jid)
            items = [
                dict(r)
                for r in c.execute(
                    """SELECT s.*,ch.paper,ch.answer output,d.split,
                json_extract(d.meta,'$.title') title FROM train_samples s JOIN train_chunks ch ON ch.id=s.chunk
                JOIN train_docs d ON d.batch=ch.batch AND d.paper=ch.paper WHERE s.job=? ORDER BY ch.id LIMIT ? OFFSET ?""",
                    (jid, limit, offset),
                )
            ]
            if darwin_job:
                t = store.task(c, darwin_job)
                if (
                    t["kind"] != "darwin_filter"
                    or t["status"] != "success"
                    or t["params"]["generation"] != jid
                ):
                    raise store.Conflict("筛选任务与候选集不匹配")
                observed = {r["chunk"]: r for r in t["result"]["survival_records"]}
                for x in items:
                    x["darwin"] = (
                        observed.get(x["chunk"]) if x["split"] == "train" else None
                    )
            total = c.execute(
                "SELECT count(*) FROM train_samples WHERE job=?", (jid,)
            ).fetchone()[0]
            return {"items": items, "total": total}

    @app.post(root + "/tasks/{jid}/retry")
    def retry(jid: int):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            t = store.task(c, jid)
            if t["status"] != "failed":
                raise store.Conflict("仅失败任务可重试")
            if (t["remote"] or {}).get("submitting"):
                raise store.Conflict("先登记百炼已受理的作业编号")
            c.execute(
                "UPDATE jobs SET status='pending',finished_at=NULL,error_msg=NULL WHERE id=?",
                (jid,),
            )
            return {"id": jid}

    @app.post(root + "/tasks/{jid}/darwin", status_code=202)
    def darwin(jid: int, r: Darwin):
        t = task(jid)
        if t["status"] != "success" or t["kind"] not in (
            "ibt_generate",
            "legacy_import",
        ):
            raise store.Conflict("需要已完成的候选集")
        return queue("darwin_filter", r, t["batch"], extra={"generation": jid})

    @app.post(root + "/tasks/{jid}/datasets", status_code=201)
    def publish(jid: int, r: Selection):
        return {"id": datasets.publish(db, jid, r.mode, r.threshold, r.darwin_job)}

    @app.get(root + "/datasets/{did}")
    def dataset(did: int):
        with db.connect() as c:
            return store.dataset(c, did)

    @app.get(root + "/datasets/{did}/{split}.{fmt}.jsonl")
    def export(
        did: int,
        split: Literal["train", "validation", "test"],
        fmt: Literal["chatml", "alpaca"],
    ):
        with db.connect() as c:
            body = store.export(c, store.dataset(c, did), split, fmt)
        return PlainTextResponse(
            body,
            media_type="application/x-ndjson",
            headers={
                "Content-Disposition": f'attachment; filename="dataset-{did}-{split}-{fmt}.jsonl"'
            },
        )

    @app.post(root + "/datasets/{did}/train", status_code=202)
    def train(did: int, r: Train):
        path = Path(r.base_model).expanduser()
        if not path.is_dir():
            raise store.Conflict("基座模型需要本机 Hugging Face 模型目录")
        return queue(
            "lora_train", r, did=did, extra={"base_model": str(path.resolve())}
        )

    @app.post(root + "/datasets/{did}/model/{action}", status_code=202)
    def use_model(did: int, action: Literal["compare", "merge"], r: UseModel):
        with db.connect() as c:
            ds = store.dataset(c, did)
            if action == "compare" and not ds["manifest"]["counts"].get("test"):
                raise store.Conflict("此版没有留出的测试样本")
            if bool(r.training_job) == bool(r.asset):
                raise store.Conflict("选择一项训练任务或已登记适配器")
            if r.training_job:
                t = store.task(c, r.training_job)
                if (t["kind"], t["dataset"], t["status"]) != (
                    "lora_train",
                    did,
                    "success",
                ):
                    raise store.Conflict("适配器与数据版本不匹配")
            else:
                a = store.one(
                    c, "SELECT * FROM train_assets WHERE id=?", (r.asset,), "资产不存在"
                )
                if (
                    a["kind"] != "adapter"
                    or not assets.available(a)
                    or not Path(r.base_model).is_dir()
                    or not r.base_model
                ):
                    raise store.Conflict("所选适配器及其原基座都必须可用")
        return queue(
            "model_compare" if action == "compare" else "lora_merge", r, did=did
        )

    @app.post(root + "/datasets/{did}/bailian", status_code=202)
    def submit_cloud(did: int, r: Cloud):
        with db.connect() as c:
            if not store.dataset(c, did)["manifest"]["counts"].get("validation"):
                raise store.Conflict(
                    "百炼会自动按行分割单一文件，请选用有独立验证论文的数据版本"
                )
        return queue("bailian_sft", r, did=did)

    @app.post(root + "/tasks/{jid}/bind-remote")
    def bind(jid: int, r: Bind):
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            t = store.task(c, jid)
            remote = t["remote"] or {}
            if (
                t["kind"] != "bailian_sft"
                or t["status"] != "failed"
                or not remote.get("submitting")
                or remote.get("job_id")
            ):
                raise store.Conflict("仅提交回执未知的任务可绑定")
            remote.update(job_id=r.job_id, submitting=False)
            c.execute(
                "UPDATE train_tasks SET remote=? WHERE id=?", (store.dump(remote), jid)
            )
            c.execute(
                "UPDATE jobs SET status='pending',finished_at=NULL,error_msg=NULL WHERE id=?",
                (jid,),
            )
        return {"id": jid}

    @app.get(root + "/assets")
    def catalog():
        return {"items": assets.catalog(db)}

    @app.post(root + "/assets", status_code=201)
    def asset(r: Asset):
        path = str(Path(r.path).expanduser().resolve())
        with db.connect() as c:
            c.execute(
                "INSERT OR IGNORE INTO train_assets(kind,label,path) VALUES(?,?,?)",
                (r.kind, r.label, path),
            )
            return {
                "id": c.execute(
                    "SELECT id FROM train_assets WHERE kind=? AND path=?",
                    (r.kind, path),
                ).fetchone()[0]
            }

    @app.post(root + "/assets/{aid}/import", status_code=201)
    def import_asset(aid: int, r: Key):
        return {"id": assets.import_rows(db, aid, str(r.request_key))}
