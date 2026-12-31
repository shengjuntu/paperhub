import hashlib
import json

from litreview_runtime.db import utc_now

from paperhub.reviews.store import Conflict, dump, one


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def init(db):
    with db.connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS train_batches(id INTEGER PRIMARY KEY,name TEXT NOT NULL,
            request_key TEXT UNIQUE,input TEXT NOT NULL,created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS train_docs(batch INTEGER,paper INTEGER,group_id TEXT,split TEXT,
            meta TEXT NOT NULL,PRIMARY KEY(batch,paper));
        CREATE TABLE IF NOT EXISTS train_chunks(id INTEGER PRIMARY KEY,batch INTEGER,paper INTEGER,
            location TEXT NOT NULL,raw TEXT NOT NULL,answer TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS train_chunks_batch ON train_chunks(batch,paper);
        CREATE TABLE IF NOT EXISTS train_tasks(id INTEGER PRIMARY KEY REFERENCES jobs(id),batch INTEGER,
            dataset INTEGER,request_key TEXT UNIQUE,params TEXT NOT NULL,result TEXT,remote TEXT);
        CREATE TABLE IF NOT EXISTS train_samples(job INTEGER,chunk INTEGER,instruction TEXT NOT NULL,
            score INTEGER,reason TEXT,PRIMARY KEY(job,chunk));
        CREATE TABLE IF NOT EXISTS train_datasets(id INTEGER PRIMARY KEY,batch INTEGER,generation INTEGER,
            selection TEXT NOT NULL,manifest TEXT NOT NULL,created TEXT NOT NULL,version_key TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS train_assets(id INTEGER PRIMARY KEY,kind TEXT,label TEXT,path TEXT,builtin_key TEXT,
            UNIQUE(kind,path));
        """)
        db._ensure_column(c, "train_assets", "builtin_key", "TEXT")
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS train_builtin ON train_assets(builtin_key)"
        )


def batch(c, bid):
    return one(c, "SELECT * FROM train_batches WHERE id=?", (bid,), "语料批次不存在")


def dataset(c, did):
    row = one(c, "SELECT * FROM train_datasets WHERE id=?", (did,), "数据集不存在")
    return {
        **dict(row),
        "selection": json.loads(row["selection"]),
        "manifest": json.loads(row["manifest"]),
    }


def task(c, jid):
    r = one(
        c,
        """SELECT t.*,j.kind,j.status,j.progress,j.error_msg,j.created_at FROM train_tasks t
      JOIN jobs j ON j.id=t.id WHERE t.id=?""",
        (jid,),
        "训练工作台任务不存在",
    )
    return {
        **dict(r),
        **{
            k: json.loads(r[k]) if r[k] else None
            for k in ("params", "result", "remote")
        },
    }


def queue(c, kind, bid, did, key, params):
    old = c.execute("SELECT id FROM train_tasks WHERE request_key=?", (key,)).fetchone()
    if old:
        t = task(c, old[0])
        if (t["kind"], t["batch"], t["dataset"], t["params"]) != (
            kind,
            bid,
            did,
            params,
        ):
            raise Conflict("此请求编号已用于其他操作")
        return old[0]
    if kind == "bailian_sft":
        prior = c.execute(
            """SELECT t.id,t.params FROM train_tasks t JOIN jobs j ON j.id=t.id
            WHERE j.kind=? AND dataset=? AND json_extract(params,'$.name')=?""",
            (kind, did, params["name"]),
        ).fetchone()
        if prior:
            existing = json.loads(prior["params"])
            if any(existing[k] != params[k] for k in ("model", "epochs")):
                raise Conflict("同名云作业已有不同参数，请另取作业名称")
            return prior["id"]
    jid = c.execute(
        "INSERT INTO jobs(kind,status,input_json,created_at) VALUES(?,'pending',?,?)",
        (kind, dump({"batch": bid, "dataset": did}), utc_now()),
    ).lastrowid
    c.execute(
        "INSERT INTO train_tasks(id,batch,dataset,request_key,params) VALUES(?,?,?,?,?)",
        (jid, bid, did, key, dump(params)),
    )
    return jid


def task_dir(db, jid):
    path = db.path.resolve().parent / (db.path.name + ".training") / str(jid)
    path.mkdir(parents=True, exist_ok=True)
    return path


def result(db, jid, data):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("UPDATE train_tasks SET result=? WHERE id=?", (dump(data), jid))
        c.execute(
            "UPDATE jobs SET status='success',progress=1,finished_at=?,error_msg=NULL WHERE id=?",
            (utc_now(), jid),
        )


def samples(c, jid):
    return [
        dict(r)
        for r in c.execute(
            """SELECT s.chunk,s.instruction,s.score,s.reason,ch.answer output,
           ch.paper,d.group_id,d.split FROM train_samples s JOIN train_chunks ch ON ch.id=s.chunk
           JOIN train_docs d ON d.batch=ch.batch AND d.paper=ch.paper WHERE s.job=? ORDER BY s.chunk""",
            (jid,),
        )
    ]


def rows(c, ds, split=None):
    members = ds["manifest"]["members"]
    data = {x["chunk"]: x for x in samples(c, ds["generation"])}
    return [
        {**data[m["chunk"]], "split": m["split"]}
        for m in members
        if not split or m["split"] == split
    ]


def export(c, ds, split, fmt):
    data = rows(c, ds, split)
    if fmt == "chatml":
        values = (
            {
                "messages": [
                    {"role": "user", "content": x["instruction"]},
                    {"role": "assistant", "content": x["output"]},
                ]
            }
            for x in data
        )
    else:
        values = (
            {
                **x,
                "dataset": ds["id"],
                "generation": ds["generation"],
                "batch": ds["batch"],
            }
            for x in data
        )
    return "".join(dump(x) + "\n" for x in values)
