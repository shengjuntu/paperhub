from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from litreview_runtime.local_scan import scan_local
from litreview_runtime.models import Paper
from litreview_runtime.parse_pipeline import parse_file_to_store


from paperhub.discovery import features, store
from paperhub.server import create_app


def add(db, key, title, abstract="", source="arxiv"):
    p = Paper(source, key, "", title, abstract, [], None, [], None, None, None, None)
    return db.upsert_paper(p)[0]


def reference(db):
    seeds = [
        add(
            db, "S", "Online streaming ASR", "Speech endpoint detection for streaming transcription.", "local"
        ),
        add(
            db,
            "T",
            "Instruction back translation",
            "instruction tuning synthetic prompts self training",
            "local",
        ),
    ]
    ids = [
        add(
            db,
            "A",
            "Joint streaming ASR endpoint detection",
            "Speech transcription with low latency segmentation",
        ),
        add(
            db,
            "B",
            "Instruction back translation for self training",
            "Synthetic prompts and instruction tuning",
            "confgrab",
        ),
        add(db, "C", "Floral pigment evolution", "Flower petal coloration"),
    ]
    return seeds, ids


def rank(db, client, tid):
    day = datetime.now(timezone.utc).date().isoformat()
    jid = client.post(f"/v1/discovery/topics/{tid}/rank", json={"first": day, "last": day}).json()["job_id"]
    assert store.run_one(db)
    job = client.get(f"/v1/discovery/jobs/{jid}").json()
    assert job["status"] == "success", job
    return jid, job["result"]


def hits(client, jid):
    return client.get(f"/v1/discovery/jobs/{jid}/papers").json()


def test_topic_specific_order_no_interest_from_whole_library_and_rerun(workspace):
    db, c = workspace
    s, ids = reference(db)
    topics = [
        c.post(
            "/v1/discovery/topics", json={"name": n, "keywords": "transcription", "paper_ids": [pid]}
        ).json()["id"]
        for n, pid in zip(["ASR", "IBT"], s)
    ]
    j1, _ = rank(db, c, topics[0])
    j2, _ = rank(db, c, topics[1])
    a, b = hits(c, j1), hits(c, j2)
    assert a["items"][0]["paper_id"] == ids[0]
    assert b["items"][0]["paper_id"] == ids[1] and b["items"][0]["neighbors"][0]["paper_id"] == s[1]
    assert b["items"][0]["baseline_rank"] > 1
    assert a["total"] == 3 and not a["items"][-1]["neighbors"]
    assert (
        c.put(f"/v1/discovery/jobs/{j2}/papers/{ids[1]}/feedback", json={"choice": "keep"}).status_code == 200
    )
    stat = hits(c, j2)["evaluation"]["score"]
    assert stat == {"kept": 1, "judged": 1, "n": 3}
    original = a["items"][0]["digest"]
    assert rank(db, c, topics[0])[1]["new_features"] == 0
    with db.connect() as conn:
        conn.execute("UPDATE papers SET abstract='Updated acoustic experiment' WHERE id=?", (ids[0],))
    assert rank(db, c, topics[0])[1]["new_features"] == 1
    assert hits(c, j1)["items"][0]["digest"] == original
    feed = c.get("/v1/discovery/feed").json()
    assert len({p["paper_id"] for p in feed["items"]}) == feed["total"]


def test_zotero_core_marks_without_seed_leakage(workspace):
    db, c = workspace
    s, ids = reference(db)
    with db.connect() as conn:
        conn.execute("INSERT INTO zotero_collections VALUES('selected',9)")
        conn.execute("INSERT INTO zotero_seeds VALUES('selected','K',?,'2019-05-01')", (s[0],))
    db.mark_paper_by_id(ids[0], "favorite", "")
    db.add_core_paper(title="Instruction back translation", topic="training", source="local", source_id="T")
    topic = c.post(
        "/v1/discovery/topics",
        json={"name": "joint", "marks": ["favorite"], "scopes": ["selected"], "core_topic": "training"},
    ).json()["id"]
    j, meta = rank(db, c, topic)
    assert meta["excluded_seeds"] == 1 and meta["seeds"] == 3
    snapshot = c.get(f"/v1/discovery/jobs/{j}").json()["snapshot"]["seeds"]
    assert {x["id"] for x in snapshot} == {s[0], s[1], ids[0]}
    assert next(x for x in snapshot if x["id"] == s[0])["added"] == "2019-05-01"


def test_empty_topic_uses_keywords_and_daily_schedule(workspace):
    db, c = workspace
    _, ids = reference(db)
    tid = c.post(
        "/v1/discovery/topics", json={"name": "IBT", "keywords": "instruction", "auto_run": True}
    ).json()["id"]
    store.schedule(db)
    store.schedule(db)
    assert store.run_one(db) and not store.run_one(db)
    j = store.job_list(db, tid)[0]["id"]
    first = hits(c, j)["items"][0]
    assert first["score"] == first["baseline"] == 1 and first["paper_id"] == ids[1]


def test_embedding_cache_validation_and_failure_keeps_old_results(workspace, monkeypatch):
    db, c = workspace
    s, _ = reference(db)
    tid = c.post("/v1/discovery/topics", json={"name": "semantic", "paper_ids": [s[0]]}).json()["id"]
    monkeypatch.setenv("PAPERHUB_EMBEDDING_BASE_URL", "http://localhost:12345/v1")
    monkeypatch.setenv("PAPERHUB_EMBEDDING_MODEL", "local-model")

    def reply(url, **kwargs):
        assert url.endswith("/v1/embeddings")
        data = [
            {"index": i, "embedding": [1, int("streaming" in text)]}
            for i, text in enumerate(kwargs["json"]["input"])
        ]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": data[::-1]})

    monkeypatch.setattr(features.requests, "post", reply)
    j, _ = rank(db, c, tid)
    assert rank(db, c, tid)[1]["new_features"] == 0
    monkeypatch.setenv("PAPERHUB_EMBEDDING_REVISION", "invalid")
    monkeypatch.setattr(
        features.requests,
        "post",
        lambda *a, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": []}),
    )
    store.enqueue(db, "radar_rank", {"first": "2000-01-01", "last": "2099-01-01"}, tid)
    store.run_one(db)
    assert store.job_list(db, tid)[0]["status"] == "failed" and hits(c, j)["total"] == 3


def test_index_rebuild_rollback_and_bilingual_queries(workspace, tmp_path):
    db, c = workspace
    pid=add(db,"2402.10001","acoustic research","语音识别")
    add(db,"2402.10002","image generation","图像生成")
    j=c.post("/v1/discovery/index",json={"clusters":1}).json()["job_id"]
    assert store.run_one(db)
    assert c.get(f"/v1/discovery/jobs/{j}").json()["status"]=="success"
    for q in ("acoustic","语音识别"):
        for route in ("/v1/discovery","/v1/hub"):
            hits=c.get(route+"/search",params=dict(q=q,cluster=0)).json()["results"]
            assert [r["paper_id"] for r in hits]==[pid]
    before = c.get("/v1/discovery/editions").json()
    failed = c.post("/v1/discovery/index", json={"clusters": 99}).json()["job_id"]
    store.run_one(db)
    assert c.get(f"/v1/discovery/jobs/{failed}").json()["status"] == "failed"
    assert before == c.get("/v1/discovery/editions").json()
    next_job = c.post("/v1/discovery/index", json={"clusters": 2}).json()["job_id"]
    store.run_one(db)
    assert c.get("/v1/discovery/editions").json()["items"][0]["job"] == next_job
    assert c.post(f"/v1/discovery/editions/{j}/activate").json()["active"] == j


def test_page_evidence_and_empty_pdf_queue(workspace, tmp_path):
    fitz = pytest.importorskip("fitz")
    db, c = workspace
    folder = tmp_path / "local"
    folder.mkdir()
    pdf = folder / "test.pdf"
    empty = folder / "blank.pdf"
    with fitz.open() as f:
        for word in ("First", "Second", "Third"):
            pg = f.new_page()
            pg.insert_text((60, 80), word + " page has evidence about ASR endpoints.")
        f.save(pdf)
    with fitz.open() as f:
        f.new_page()
        f.save(empty)
    scan_local(db, folder)
    files = {Path(r["path"]).name: r for r in db.list_files()}
    f = files["test.pdf"]
    pid = f["paper_id"]
    r = parse_file_to_store(
        db, file_id=f["id"], path=pdf, paper_id=pid, backend_name="simple", target_pages="2"
    )
    assert [p["page_no"] for p in db.list_pages(parse_run_id=r["parse_run_id"])] == [2]
    card = c.post(f"/v1/papers/{pid}/reading-card/generate", json={}).json()
    assert card["evidence"][0]["page_start"] == 2 and "Second" in card["evidence"][0]["snippet"]
    assert "Second" in c.get(f"/v1/papers/{pid}/reading-card.md").text
    f = files["blank.pdf"]
    parse_file_to_store(db, file_id=f["id"], path=empty, paper_id=f["paper_id"], backend_name="simple")
    assert c.get("/v1/discovery/reading-queue?state=empty").json()["items"][0]["id"] == f["id"]


def test_conference_backfill_cross_source_and_no_title_only_summary(workspace, monkeypatch):
    from confgrab.model import PaperRecord

    from paperhub.harvest import sources, worker
    from paperhub.harvest import store as harvest

    db, c = workspace
    pid = add(db, "2301.12345", "Old joint ASR study")
    item = PaperRecord(
        venue="ICLR", year=2023, paper_id="forum", title="Old joint ASR study", arxiv_id="2301.12345"
    )
    monkeypatch.setattr(
        sources, "adapter_for", lambda *_: SimpleNamespace(iter_papers=lambda _: iter([item]))
    )
    job = harvest.submit(db, harvest.Request(source="conference", venue="iclr", year=2023))
    worker.run_one(db)
    tid = store.save_topic(db, store.Topic(name="ASR"))
    jid = store.enqueue(db, "radar_rank", dict(first="2018-01-01", last="2018-01-01", job_id=job), tid)
    store.run_one(db)
    result = hits(c, jid)
    assert result["total"] == 1
    h = result["items"][0]
    assert (
        h["paper_id"] == pid
        and h["basis"] == "标题"
        and any("历史会议" in x and "arXiv" in x for x in h["labels"])
    )
    assert c.post(f"/v1/discovery/jobs/{jid}/papers/{pid}/brief").status_code == 409


def test_title_and_authors_separated_on_isca_archive():
    from confgrab.adapters.interspeech import parse_index_html

    html = '<h4>Session</h4><a href="ab24_interspeech.html"><p>Actual <em>title</em><br/><span class="w3-text w3-text-theme">A First, B Second</span></p></a>'
    item = parse_index_html(html, index_url="https://www.isca-archive.org/interspeech_2024/index.html")[0]
    assert item["title"] == "Actual title" and item["authors"] == ["A First", "B Second"]


def test_partial_parse_keeps_other_pages_only_for_same_file_revision(workspace, tmp_path):
    import fitz

    from paperhub.discovery.pages import current_pages

    db, _ = workspace
    root = tmp_path / "files"
    root.mkdir()
    path = root / "example.pdf"

    def rewrite(label):
        with fitz.open() as doc:
            for n in (1, 2):
                doc.new_page().insert_text((50, 80), f"{label} page {n}")
            doc.save(path)

    rewrite("Original")
    scan_local(db, root)
    f = db.list_files()[0]

    def extract(target):
        parse_file_to_store(
            db, file_id=f["id"], paper_id=f["paper_id"], path=path, backend_name="simple", target_pages=target
        )

    extract("1")
    extract("2")
    with db.connect() as conn:
        assert [r["page_no"] for r in current_pages(conn, f["paper_id"])[1]] == [1, 2]
    rewrite("Replacement revision")
    scan_local(db, root)
    extract("2")
    with db.connect() as conn:
        result = current_pages(conn, f["paper_id"])[1]
    assert [r["page_no"] for r in result] == [2] and "Replacement" in result[0]["text"]


def test_summary_is_source_bound_and_reuses_cached_generation(workspace, monkeypatch):
    import yaml
    from litreview_runtime import llm_client

    db, default = workspace
    _, ids = reference(db)
    tid = store.save_topic(db, store.Topic(name="ASR"))
    jid, _ = rank(db, default, tid)
    endpoint = f"/v1/discovery/jobs/{jid}/papers/{ids[0]}/brief"
    assert default.post(endpoint).status_code == 409
    config = db.path.parent / "paperhub.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg["llm"] = {"enabled": True, "model": "test", "provider": "mock"}
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    calls = []

    def generate(messages):
        calls.append(messages[1].content)
        return {"summary": "该文研究语音分段。"}

    monkeypatch.setattr(llm_client, "make_llm_client", lambda _: SimpleNamespace(chat_json=generate))
    c = TestClient(create_app(str(config)))
    a = c.post(endpoint)
    b = c.post(endpoint)
    assert a.status_code == 200 and a.json() == b.json() and a.json()["basis"] == "论文摘要"
    assert len(calls) == 1 and "segmentation" in calls[0]
    report = c.get(f"/v1/discovery/jobs/{jid}/report.md")
    assert report.status_code == 200 and "关键词名次" in report.text
