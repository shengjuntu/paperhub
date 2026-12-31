"""Topic settings, ranking runs and published search editions."""

import hashlib
import json
from datetime import date, datetime, timezone

from litreview_runtime.db import utc_now
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Topic(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    auto_run: bool = False
    keywords: str = Field(default="", max_length=2000)
    paper_ids: list[int] = Field(default_factory=list, max_length=2000)
    scopes: list[str] = Field(default_factory=list, max_length=100)
    marks: list[str] = Field(default_factory=list)
    core_topic: str = Field(default="", max_length=200)

    @field_validator("marks")
    @classmethod
    def valid_marks(cls, values):
        if set(values) - {"favorite", "core_candidate", "deep_read"}:
            raise ValueError("未知的种子标记")
        return sorted(set(values))


class Window(BaseModel):
    first: date
    last: date
    job_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def dates(self):
        if self.first > self.last:
            raise ValueError("起始日期晚于结束日期")
        return self


def search_root(db):
    return db.path.resolve().parent / ("search-" + hashlib.sha256(db.path.name.encode()).hexdigest()[:12])


def init(db):
    from paperhub.harvest import store as harvest

    harvest.init(db)
    with db.connect() as c:
        c.executescript("""
        CREATE INDEX IF NOT EXISTS harvest_ref_paper ON harvest_refs(paper_id);
        CREATE INDEX IF NOT EXISTS harvest_item_paper ON harvest_items(paper_id,job);
        CREATE INDEX IF NOT EXISTS indexed_page_paper ON paper_pages(paper_id,parse_run_id);
        CREATE TABLE IF NOT EXISTS radar_topics(id INTEGER PRIMARY KEY, name TEXT UNIQUE, config TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS discovery_jobs(id INTEGER PRIMARY KEY REFERENCES jobs(id), topic_id INTEGER,
            snapshot TEXT, result TEXT);
        CREATE TABLE IF NOT EXISTS radar_hits(job INTEGER REFERENCES discovery_jobs(id),paper_id INTEGER,
            score REAL,baseline REAL,details TEXT NOT NULL,PRIMARY KEY(job,paper_id));
        CREATE INDEX IF NOT EXISTS radar_order ON radar_hits(job,score DESC,paper_id);
        CREATE INDEX IF NOT EXISTS radar_baseline ON radar_hits(job,baseline DESC,paper_id);
        CREATE TABLE IF NOT EXISTS radar_schedule(topic INTEGER PRIMARY KEY,watermark TEXT);
        CREATE TABLE IF NOT EXISTS radar_notes(job INTEGER,paper_id INTEGER,model TEXT,digest TEXT,basis TEXT,
          note TEXT NOT NULL,PRIMARY KEY(job,paper_id,model,digest));
        CREATE TABLE IF NOT EXISTS radar_feedback(topic INTEGER,paper_id INTEGER,choice TEXT,updated TEXT,
            PRIMARY KEY(topic,paper_id));
        CREATE TABLE IF NOT EXISTS radar_features(model TEXT,digest TEXT,data BLOB NOT NULL,PRIMARY KEY(model,digest));
        CREATE TABLE IF NOT EXISTS search_editions(job INTEGER PRIMARY KEY,path TEXT NOT NULL,docs INTEGER,
            clusters INTEGER,created TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS search_active(singleton INTEGER PRIMARY KEY CHECK(singleton=1),job INTEGER REFERENCES search_editions(job));
        """)

        from .changes import install

        install(c)
        # Incremental writes must stay with this workspace even if its directory
        # was copied to another computer and the old absolute path still exists.
        root = search_root(db)
        for row in c.execute("SELECT job,path FROM search_editions").fetchall():
            local = str(root / f"edition-{row['job']}.sqlite3")
            if row["path"] != local:
                c.execute("UPDATE search_editions SET path=? WHERE job=?", (local, row["job"]))


def save_topic(db, topic, tid=None):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        for pid in set(topic.paper_ids):
            if not c.execute("SELECT 1 FROM papers WHERE id=?", (pid,)).fetchone():
                raise ValueError(f"论文 #{pid} 不存在")
        for scope in set(topic.scopes):
            if not c.execute("SELECT 1 FROM zotero_collections WHERE scope=?", (scope,)).fetchone():
                raise ValueError(f"收藏夹尚未同步 {scope}")
        args = (topic.name, topic.model_dump_json())
        if tid is None:
            return c.execute("INSERT INTO radar_topics(name,config) VALUES(?,?)", args).lastrowid
        if not c.execute("UPDATE radar_topics SET name=?,config=? WHERE id=?", (*args, tid)).rowcount:
            raise KeyError(tid)
        return tid


def enqueue(db, kind, params, tid=None):
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        return enqueue_in(c, kind, params, tid)


def enqueue_in(c, kind, params, tid):
    if tid is not None:
        q = c.execute("SELECT config FROM radar_topics WHERE id=?", (tid,)).fetchone()
        if not q:
            raise KeyError(tid)
        params = {**params, "topic": json.loads(q[0])}
    body = json.dumps(params, sort_keys=True, ensure_ascii=False)
    old = c.execute(
        """SELECT j.id FROM jobs j JOIN discovery_jobs d ON d.id=j.id
         WHERE j.kind=? AND d.topic_id IS ? AND input_json=? AND status IN ('running','pending')""",
        (kind, tid, body),
    ).fetchone()
    if old:
        return old[0]
    jid = c.execute(
        "INSERT INTO jobs(kind,status,input_json,created_at) VALUES(?,'pending',?,?)",
        (kind, body, utc_now()),
    ).lastrowid
    c.execute("INSERT INTO discovery_jobs(id,topic_id) VALUES(?,?)", (jid, tid))
    return jid


def enqueue_scan(c, batch):
    """Combine ready directory runs without parsing files from opted-out sources."""
    pending = c.execute("""SELECT j.id,j.input_json FROM jobs j JOIN discovery_jobs d ON d.id=j.id
        WHERE j.kind='search_build' AND j.status='pending'
        AND json_type(j.input_json,'$.batches')='array' ORDER BY j.id LIMIT 1""").fetchone()
    if pending:
        params = json.loads(pending[1])
        if batch not in params["batches"]:
            params["batches"].append(batch)
            c.execute("UPDATE jobs SET input_json=? WHERE id=?", (json.dumps(params), pending[0]))
        return pending[0]
    return enqueue_in(
        c, "search_build", {"mode": "incremental", "parse_pending": True, "batches": [batch]}, None
    )


def job_list(db, tid=None):
    with db.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                """SELECT d.id,d.topic_id,j.kind,j.status,j.created_at,j.finished_at,j.error_msg,
          j.progress,d.result FROM discovery_jobs d JOIN jobs j ON d.id=j.id WHERE j.kind != 'review_generate' AND (? IS NULL OR d.topic_id=?)
          ORDER BY d.id DESC LIMIT 100""",
                (tid, tid),
            )
        ]


def run_one(db, *, background=False):
    # The Web application runs a dedicated PDF consumer. Let it publish first,
    # without blocking the acquisition loop or parsing the same files twice.
    ready = ""
    if background:
        ready = """AND NOT (j.kind='search_build'
            AND coalesce(json_extract(j.input_json,'$.parse_pending'),0)
            AND EXISTS (SELECT 1 FROM reading_tasks r JOIN paper_files f ON f.id=r.file_id
                WHERE r.state IN ('running','waiting') AND f.discovered_at<=j.created_at))"""
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("""SELECT j.* FROM jobs j JOIN discovery_jobs d ON j.id=d.id WHERE j.status='pending'
                     AND NOT (j.kind='search_build' AND json_type(j.input_json,'$.batches') IS 'array'
                     AND EXISTS (SELECT 1 FROM jobs h WHERE h.kind='collect_local' AND h.id<j.id
                         AND h.status IN ('pending','running') AND json_extract(h.input_json,'$.prepare_index')=1))
                     """ + ready + " ORDER BY j.id LIMIT 1").fetchone()
        if not row:
            return False
        jid = row["id"]
        c.execute(
            "UPDATE jobs SET status='running',started_at=?,error_msg=NULL WHERE id=?", (utc_now(), jid)
        )
    try:
        params = json.loads(row["input_json"])
        if row["kind"] == "radar_rank":
            from .rank import publish
        elif row["kind"] == "review_generate":
            from paperhub.reviews.generate import publish
        elif row["kind"] == "cluster_rebuild":
            from .index import recluster as publish
        elif row["kind"] == "search_build":
            from .index import publish
            params["pdf_worker"] = background
        else:
            raise ValueError(f"未知的分析任务 {row['kind']}")
        publish(db, jid, params)
    except Exception as exc:
        with db.connect() as c:
            c.execute(
                "UPDATE jobs SET status='failed',finished_at=?,error_msg=? WHERE id=?",
                (utc_now(), str(exc), jid),
            )
    return True


def finish(c, jid, summary, snapshot):
    c.execute(
        "UPDATE discovery_jobs SET result=?,snapshot=? WHERE id=?",
        (json.dumps(summary, ensure_ascii=False), json.dumps(snapshot, ensure_ascii=False), jid),
    )
    c.execute("UPDATE jobs SET status='success',progress=1,finished_at=? WHERE id=?", (utc_now(), jid))


def recover(db):
    with db.connect() as c:
        c.execute(
            "UPDATE jobs SET status='pending' WHERE status='running' AND id IN (SELECT id FROM discovery_jobs)"
        )


def schedule(db):
    """Refresh enabled daily views on a new UTC date, source completion or topic edit."""
    today = datetime.now(timezone.utc).date().isoformat()
    with db.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        topics = c.execute(
            "SELECT * FROM radar_topics WHERE json_extract(config,'$.auto_run')=1"
        ).fetchall()
        if not topics:
            return
        source = c.execute("""SELECT count(*),coalesce(sum(h.attempt),0),max(j.finished_at) FROM jobs j JOIN harvest_runs h ON h.id=j.id
            WHERE j.status IN ('partial','success') AND j.kind IN ('collect_arxiv','collect_conference','collect_zotero','collect_local')""").fetchone()
        for t in topics:
            token = json.dumps([today, list(source), t["config"]], ensure_ascii=False)
            old = c.execute("SELECT watermark FROM radar_schedule WHERE topic=?", (t["id"],)).fetchone()
            if old and old[0] == token:
                continue
            enqueue_in(
                c,
                "radar_rank",
                {"first": today, "last": today, "job_id": None, "auto_watermark": token},
                t["id"],
            )
            c.execute("INSERT OR REPLACE INTO radar_schedule VALUES(?,?)", (t["id"], token))
