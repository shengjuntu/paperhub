import hashlib
import json
from uuid import uuid4

import fitz
import requests
import yaml
from fastapi.testclient import TestClient
from litreview_runtime.local_scan import scan_local
from litreview_runtime.parse_pipeline import parse_file_to_store
from test_discovery import add

from paperhub.cli import main
from paperhub.server import create_app
from paperhub.training import cloud, corpus, generate, store, worker

ROOT = "/v1/training"


def key(**values):
    return {"request_key": str(uuid4()), **values}


def post(c, path, data):
    r = c.post(ROOT + path, json=data)
    assert r.is_success, r.text
    return r.json()["id"]


def install_teacher(db, monkeypatch):
    cfg = db.path.parent / "paperhub.yaml"
    data = yaml.safe_load(cfg.read_text())
    data["llm"] = {"enabled": True, "provider": "openai_compatible", "model": "fixture"}
    cfg.write_text(yaml.safe_dump(data))
    calls = []

    class Teacher:
        def chat_json(self, messages, *, schema_hint):
            spec = json.loads(messages[-1].content)
            calls.append(spec)
            if "passage" in spec:
                return {"instruction": "What does " + spec["passage"][:24] + " mean?"}
            return {"score": 4, "reason": "Matched passage"}

    monkeypatch.setattr(generate, "make_llm_client", lambda _: Teacher())
    return TestClient(create_app(str(cfg))), calls


def corpus_run(workspace, monkeypatch):
    db, _ = workspace
    c, calls = install_teacher(db, monkeypatch)
    ids = [
        add(
            db,
            f"2501.0000{i}",
            f"Separate title {i} about {word}",
            f"Study {word} investigates a distinct recognition method and measures {word} accuracy with a known validation dataset.",
        )
        for i, word in enumerate(["beaver", "otter", "maple", "birch", "swan"], 1)
    ]
    body = key(name="animal studies", source="ids", paper_ids=ids)
    bid = post(c, "/batches", body)
    assert post(c, "/batches", body) == bid
    jid = post(c, f"/batches/{bid}/generate", key())
    assert (
        worker.run_one(db)
        and c.get(ROOT + f"/tasks/{jid}").json()["status"] == "success"
    )
    return db, c, bid, jid, calls


def test_freeze_generation_export_and_model_boundary(workspace, monkeypatch):
    db, c, _, jid, calls = corpus_run(workspace, monkeypatch)
    assert len(calls) == 10
    did = post(c, f"/tasks/{jid}/datasets", {"threshold": 4})
    assert did == post(c, f"/tasks/{jid}/datasets", {})
    ds = c.get(ROOT + f"/datasets/{did}").json()
    assert ds["manifest"]["counts"] == {"train": 3, "validation": 1, "test": 1}
    groups = {}
    for split in ("train", "validation", "test"):
        rows = [
            json.loads(s)
            for s in c.get(
                ROOT + f"/datasets/{did}/{split}.alpaca.jsonl"
            ).text.splitlines()
        ]
        msgs = [
            json.loads(s)["messages"]
            for s in c.get(
                ROOT + f"/datasets/{did}/{split}.chatml.jsonl"
            ).text.splitlines()
        ]
        for x, m in zip(rows, msgs):
            assert groups.setdefault(x["group_id"], split) == split
            src = c.get(ROOT + f"/chunks/{x['chunk']}").json()
            assert (
                src["raw"] == m[1]["content"] == x["output"]
                and m[0]["content"] == x["instruction"]
            )
    out = db.path.parent / "heldout.jsonl"
    assert (
        main(
            [
                "--config",
                str(db.path.parent / "paperhub.yaml"),
                "training-export",
                str(did),
                "--split",
                "test",
                "--format",
                "chatml",
                "--output",
                str(out),
            ]
        )
        == 0
    )
    assert (
        out.read_text(encoding="utf-8")
        == c.get(ROOT + f"/datasets/{did}/test.chatml.jsonl").text
    )
    with db.connect() as cx:
        cx.execute("UPDATE papers SET abstract='Changed metadata'")
    assert c.get(ROOT + f"/datasets/{did}").json() == ds
    assert (
        c.post(
            ROOT + f"/datasets/{did}/model/compare", json=key(training_job=jid)
        ).status_code
        == 409
    )


def test_transitive_family_quarantine_and_scientific_numbers():
    docs = [
        {"id": 1, "keys": ["doi:a"], "chunks": ["a"]},
        {"id": 2, "keys": ["doi:a", "sha:b"], "chunks": ["b"]},
        {"id": 3, "keys": ["sha:b"], "chunks": ["c"]},
        {"id": 4, "keys": ["x"], "chunks": ["x"]},
        {"id": 5, "keys": ["y"], "chunks": []},
    ]
    corpus.families(docs, 17, 10, 10)
    assert len({(d["group"], d["split"]) for d in docs[:3]}) == 1
    assert docs[3]["split"] != docs[0]["split"]
    x = "Accuracy improved by 12.75% in condition A and 2.06% in condition B.\nThe authors report both ranges."
    a, b, s = next(iter(corpus.pieces(x)))
    assert "12.75%" in s and "2.06%" in s and x[a:b] == x


def test_recovery_after_grading_failure(workspace, monkeypatch):
    db, _ = workspace
    c, calls = install_teacher(db, monkeypatch)
    pid = add(
        db,
        "trial",
        "A paper",
        "A controlled measurement of segmentation quality with sufficient detail to construct a question.",
    )
    bid = post(c, "/batches", key(name="recovery", source="ids", paper_ids=[pid]))
    old = generate.ask

    def fail(client, prompt, data, name, props):
        if name == "grade_pair":
            raise RuntimeError("fixture timeout")
        return old(client, prompt, data, name, props)

    monkeypatch.setattr(generate, "ask", fail)
    jid = post(c, f"/batches/{bid}/generate", key())
    worker.run_one(db)
    assert c.get(ROOT + f"/tasks/{jid}").json()["status"] == "failed"
    assert c.post(ROOT + f"/tasks/{jid}/datasets", json={}).status_code == 409
    monkeypatch.setattr(generate, "ask", old)
    assert post(c, f"/tasks/{jid}/retry", {}) == jid and worker.run_one(db)
    assert sum("passage" in x for x in calls) == 1


def test_archived_training_page_and_snapshot(workspace, tmp_path):
    db, c = workspace
    folder = tmp_path / "pdfs"
    folder.mkdir()
    p = folder / "2501.00720.pdf"
    with fitz.open() as d:
        d.new_page()
        d.new_page().insert_text(
            (40, 80),
            "Endpoint detection is evaluated using latency and recognition quality on a held-out test dataset.",
        )
        d.save(p)
    data = p.read_bytes()
    scan_local(db, folder)
    f = db.list_files()[0]
    parse_file_to_store(
        db,
        file_id=f["id"],
        paper_id=f["paper_id"],
        path=p,
        backend_name="simple",
        target_pages="2",
    )
    bid = post(c, "/batches", key(name="pdf", source="ids", paper_ids=[f["paper_id"]]))
    cid = c.get(ROOT + f"/batches/{bid}/chunks").json()["items"][0]["id"]
    src = c.get(ROOT + f"/chunks/{cid}").json()
    assert (
        src["location"]["page"] == 2
        and src["location"]["archived_pdf"] == hashlib.sha256(data).hexdigest()
    )
    p.unlink()
    copy = tmp_path / "copy"
    main(["--config", str(db.path.parent / "paperhub.yaml"),"snapshot", str(copy)])
    cc = TestClient(create_app(str(copy / "paperhub.yaml")))
    assert cc.get(ROOT + f"/chunks/{cid}/pdf").content == data


def test_legacy_assets_and_unknown_provenance(workspace, tmp_path):
    _, c = workspace
    assert c.get(ROOT+"/assets").json()["items"]==[]
    src=tmp_path/"samples.jsonl"
    src.write_text("\n".join(json.dumps(dict(docid=i+1,instruction=f"topic {i}?",output=f"answer {i}")) for i in range(20)),encoding="utf-8")
    post(c,"/assets",{"kind":"survivors","label":"test","path":str(src)})
    s=c.get(ROOT+"/assets").json()["items"][0]
    assert s["rows"]==20
    data = key()
    jid = post(c, f"/assets/{s['id']}/import", data)
    assert jid == post(c, f"/assets/{s['id']}/import", data)
    r = c.get(ROOT + f"/tasks/{jid}").json()
    assert r["result"]["imported"] == 20
    did = post(c, f"/tasks/{jid}/datasets", {"mode": "legacy"})
    ds = c.get(ROOT + f"/datasets/{did}").json()
    assert ds["manifest"]["counts"]["train"] > 0
    sample = c.get(ROOT + f"/tasks/{jid}/samples").json()["items"][0]
    s = c.get(ROOT + f"/chunks/{sample['chunk']}").json()
    assert s["location"]["docid"] and "page" not in s["location"] and s["paper"] < 0
    path = tmp_path / "unknown.jsonl"
    path.write_text(json.dumps({"instruction": "q", "output": "a"}))
    aid = post(c, "/assets", {"kind": "ibt", "label": "unknown", "path": str(path)})
    assert c.post(ROOT + f"/assets/{aid}/import", json=key()).status_code == 409


def test_cloud_idempotent_two_uploads_remote_reconciliation(workspace, monkeypatch):
    db, c, _, g, _ = corpus_run(workspace, monkeypatch)
    did = post(c, f"/tasks/{g}/datasets", {})
    u = f"/datasets/{did}/bailian"
    payload = key(model="qwen-test", name="qa", confirm_submission=True)
    assert (
        c.post(ROOT + u, json={**payload, "confirm_submission": False}).status_code
        == 422
    )
    jid = post(c, u, payload)
    assert post(c, u, {**payload, "request_key": str(uuid4())}) == jid
    uploads = {}
    submits = []
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test")

    class Reply:
        status_code = 200

        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

    def send(url, **kw):
        if url.endswith("/files"):
            name, data, _ = kw["files"]["files"]
            uploads[name] = data
            return Reply({"data": {"uploaded_files": [{"file_id": name}]}})
        submits.append(kw["json"])
        raise requests.Timeout("unknown outcome")

    monkeypatch.setattr(cloud.requests, "post", send)
    worker.run_one(db)
    assert (
        set(uploads) == {"train.jsonl", "validation.jsonl"}
        and submits[0]["validation_datasets"][0]["file_id"] == "validation.jsonl"
    )
    assert c.post(ROOT + f"/tasks/{jid}/retry", json={}).status_code == 409
    assert c.post(
        ROOT + f"/tasks/{jid}/bind-remote", json={"job_id": "existing"}
    ).is_success
    monkeypatch.setattr(
        cloud.requests,
        "get",
        lambda *a, **kw: Reply(
            {
                "output": {
                    "job_id": "existing",
                    "status": "SUCCEEDED",
                    "finetuned_output": "result",
                }
            }
        ),
    )
    worker.run_one(db)
    assert (
        c.get(ROOT + f"/tasks/{jid}").json()["result"]["finetuned_output"] == "result"
    )
    assert len(submits) == 1


def test_independent_darwin_and_holdout_duplicate_removal(workspace, monkeypatch):
    db, c, bid, jid, _ = corpus_run(workspace, monkeypatch)
    with db.connect() as cx:
        rows = store.samples(cx, jid)
        tr = [r for r in rows if r["split"] == "train"]
        te = next(r for r in rows if r["split"] == "test")
        cx.execute(
            "UPDATE train_samples SET instruction=? WHERE job=? AND chunk=?",
            (te["instruction"], jid, tr[0]["chunk"]),
        )
        cx.execute(
            "UPDATE train_samples SET score=2 WHERE job=? AND chunk=?",
            (jid, tr[1]["chunk"]),
        )
        dj = store.queue(
            cx, "darwin_filter", bid, None, str(uuid4()), {"generation": jid}
        )
    keep = [tr[1]["chunk"], tr[2]["chunk"]]
    store.result(
        db,
        dj,
        {
            "survivors": keep,
            "survival_records": [
                {"chunk": i, "routing": {"match": 2, "mismatch": 1}} for i in keep
            ],
        },
    )

    def edition(mode):
        did = post(
            c,
            f"/tasks/{jid}/datasets",
            {"mode": mode, "threshold": 4, "darwin_job": dj},
        )
        return c.get(ROOT + f"/datasets/{did}").json()["manifest"]

    a, b, together = edition("ibt"), edition("darwin"), edition("union")
    assert tr[0]["chunk"] in a["dedup_excluded"] and tr[1]["chunk"] not in [
        x["chunk"] for x in a["members"]
    ]
    assert b["counts"]["train"] == 2 and a["training_pool"]["intersection"] == 1
    assert [x for x in a["members"] if x["split"] != "train"] == [
        x for x in together["members"] if x["split"] != "train"
    ]
    result = c.get(ROOT + f"/tasks/{jid}/samples?darwin_job={dj}").json()["items"]
    assert (
        next(x for x in result if x["chunk"] == keep[0])["darwin"]["routing"]["match"]
        == 2
    )


def test_index_selectors_freeze_the_active_edition(workspace):
    from paperhub.discovery import store as discovery

    db, c = workspace
    pid = add(
        db,
        "2501.95433",
        "Acoustical model trial",
        "The intended acoustical research describes how spectral features improve accuracy for this recording.",
    )
    j = c.post("/v1/discovery/index", json={"clusters": 1}).json()["job_id"]
    assert discovery.run_one(db)
    for mode, criteria in [
        ("cluster", {"cluster": 0}),
        ("fulltext", {"query": "spectral"}),
    ]:
        bid = post(c, "/batches", key(name=mode, source=mode, **criteria))
        b = c.get(ROOT + f"/batches/{bid}").json()
        assert b["input"]["selector"]["edition"] == j and [
            p["paper"] for p in b["papers"]
        ] == [pid]


def test_cloud_rejects_absent_validation_and_snapshot_does_not_resubmit(
    workspace, monkeypatch, tmp_path
):
    db, c, _, gen, _ = corpus_run(workspace, monkeypatch)
    did = post(c, f"/tasks/{gen}/datasets", {})
    payload = key(name="remote", model="test", confirm_submission=True)
    jid = post(c, f"/datasets/{did}/bailian", payload)
    target = tmp_path / "cloned"
    main(["--config", str(db.path.parent / "paperhub.yaml"),"snapshot", str(target)])
    clone = TestClient(create_app(str(target / "paperhub.yaml")))
    assert clone.get(ROOT + f"/tasks/{jid}").json()["status"] == "failed"
    assert clone.post(ROOT + f"/tasks/{jid}/retry", json={}).status_code == 409
    with db.connect() as cx:
        ds = store.dataset(cx, did)
        ds["manifest"]["counts"].pop("validation")
        cx.execute(
            "UPDATE train_datasets SET manifest=? WHERE id=?",
            (store.dump(ds["manifest"]), did),
        )
    assert c.post(ROOT + f"/datasets/{did}/bailian", json=payload).status_code == 409
