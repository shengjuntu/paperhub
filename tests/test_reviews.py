import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import fitz
import yaml
from fastapi.testclient import TestClient
from litreview_runtime.local_scan import scan_local
from litreview_runtime.parse_pipeline import parse_file_to_store
from test_discovery import add, rank, reference


from paperhub.cli import main
from paperhub.discovery import store as discovery
from paperhub.reviews import generate, store
from paperhub.server import create_app


def make_topic(c):
    tid = c.post(
        "/v1/discovery/topics", json={"name": "endpointing", "keywords": "streaming"}
    ).json()["id"]
    root = f"/v1/reviews/topics/{tid}"
    assert c.put(
        root + "/scope", json={"question": "Which components affect latency?"}
    ).is_success
    return root


def take(c, root, pid, key="abstract", quote=None, note=""):
    url = f"/v1/reviews/papers/{pid}/sources"
    src = c.get(url, params={"key": key}).json()
    req = {
        "key": key,
        "token": src["token"],
        "quote": quote or src["text"].strip(),
        "note": note,
    }
    r = c.post(f"{root}/papers/{pid}/evidence", json=req)
    assert r.is_success, r.text
    return r.json()["id"], req


def submit(c, root, engine="extractive"):
    r = c.post(root + "/versions", json={"request_key": str(uuid4()), "engine": engine})
    assert r.status_code == 202, r.text
    return r.json()["version"]


def test_radar_decisions_snapshot_and_diff(workspace):
    db, c = workspace
    _, papers = reference(db)
    a, b = papers[:2]
    root = make_topic(c)
    tid = int(root.rsplit("/", 1)[1])
    jid, _ = rank(db, c, tid)
    feedback = f"/v1/discovery/jobs/{jid}/papers/{a}/feedback"
    assert c.put(feedback, json={"choice": "keep"}).is_success
    assert c.get(root).json()["papers"][0]["id"] == a
    eid, req = take(c, root, a)
    assert take(c, root, a)[0] == eid
    assert (
        c.post(
            f"{root}/papers/{a}/evidence", json={**req, "quote": "invented"}
        ).status_code
        == 409
    )
    submit(c, root)
    with db.connect() as conn:
        conn.execute(
            "UPDATE papers SET title='NEW',abstract='new abstract' WHERE id=?", (a,)
        )
    assert c.post(f"{root}/papers/{a}/evidence", json=req).status_code == 409
    assert c.delete(f"{root}/evidence/{eid}").is_success
    c.put(f"{root}/papers/{a}", json={"choice": "skip", "reason": "out of scope"})
    assert discovery.run_one(db)
    v1 = root + "/versions/1"
    old = c.get(v1).json()
    assert (
        old["input"]["evidence"][0]["quote"] == req["quote"] and old["body"]["claims"]
    )
    assert c.post(v1 + "/publish", json={"etag": old["etag"]}).is_success
    assert c.put(v1, json={**old["body"], "etag": old["etag"]}).status_code == 409
    assert (
        c.get(f"/v1/discovery/jobs/{jid}/papers").json()["items"][0]["choice"] == "skip"
    )
    c.put(f"{root}/papers/{b}", json={"choice": "keep", "reason": "relevant"})
    take(c, root, b)
    assert submit(c, root) == 2 and discovery.run_one(db)
    diff = c.get(root + "/versions/2/compare?base=1").json()
    assert [r["id"] for r in diff["paper_removed"]] == [a] and [
        r["id"] for r in diff["paper_added"]
    ] == [b]
    assert (
        diff["evidence_removed"] == [eid]
        and len(diff["claim_added"]) == len(diff["claim_removed"]) == 1
    )
    assert c.get(v1 + f"/evidence/{eid}").json()["paper"]["title"] != "NEW"
    assert c.get(root + f"/versions/2/evidence/{eid}").status_code == 404
    assert req["quote"] in c.get(v1 + "/report.md").text
    lines = [json.loads(s) for s in c.get(v1 + "/report.jsonl").text.splitlines()]
    assert [x["type"] for x in lines] == ["version", "selection", "evidence", "claim"]
    c.put(feedback, json={"choice": "clear"})
    assert (
        c.get(root + f"/papers/{a}/history").json()["items"][0]["choice"] == "pending"
    )
    assert all(j["kind"] == "radar_rank" for j in discovery.job_list(db, tid))


def test_pdf_replacement_and_workspace_clone(workspace, tmp_path):
    db, c = workspace
    root = make_topic(c)
    folder = tmp_path / "papers"
    folder.mkdir()
    path = folder / "paper.pdf"

    def write(text):
        with fitz.open() as doc:
            doc.new_page()
            doc.new_page().insert_text((60, 80), text)
            doc.save(path)

    write("Old endpointing experiment.")
    old = path.read_bytes()
    scan_local(db, folder)
    f = db.list_files()[0]
    pid = f["paper_id"]

    def parse():
        parse_file_to_store(
            db,
            file_id=f["id"],
            path=path,
            paper_id=pid,
            backend_name="simple",
            target_pages="2",
        )

    parse()
    c.put(f"{root}/papers/{pid}", json={"choice": "keep"})
    eid, req = take(c, root, pid, "page/2")
    submit(c, root)
    discovery.run_one(db)
    url = root + f"/versions/1/evidence/{eid}/pdf"
    assert c.get(url).content == old and list(
        (db.path.parent / (db.path.name + ".review-files") / "pdf").glob("*.pdf")
    )
    write("Replacement text.")
    assert c.post(f"{root}/papers/{pid}/evidence", json=req).status_code == 409
    scan_local(db, folder)
    parse()
    assert take(c, root, pid, "page/2")[0] != eid
    path.unlink()
    assert c.get(url).content == old
    clone = tmp_path / "copy"
    main(["--config", str(db.path.parent / "paperhub.yaml"),"snapshot", str(clone)])
    cc = TestClient(create_app(str(clone / "paperhub.yaml")))
    assert cc.get(url).content == old


def test_abstract_and_idempotent_submission(workspace, tmp_path):
    db, c = workspace
    root = make_topic(c)
    pid=add(db,"2503.12345","Acoustic tests","A sequence of original source sentences about acoustic processing and recognition.")
    src=next(x for x in c.get(f"/v1/reviews/papers/{pid}/sources").json()["items"] if x["kind"]=="abstract")
    c.put(f"{root}/papers/{pid}", json={"choice": "keep"})
    take(c, root, pid, src["key"])
    key = str(uuid4())

    def post():
        return c.post(root + "/versions", json={"request_key": key}).json()

    with ThreadPoolExecutor(4) as pool:
        copies = list(pool.map(lambda _: post(), range(4)))
    assert len({x["job"] for x in copies}) == 1
    assert discovery.run_one(db)
    body = c.get(root + "/versions/1").json()
    e = body["input"]["evidence"][0]
    assert (
        "page" not in e["source"] and not e["pdf_sha256"] and not discovery.run_one(db)
    )
    assert post() == copies[0]


def test_llm_map_reduce_citations_draft_edit_and_recovery(workspace, monkeypatch):
    db, _ = workspace
    path = db.path.parent / "paperhub.yaml"
    cfg = yaml.safe_load(path.read_text())
    cfg["llm"] = {
        "enabled": True,
        "provider": "openai_compatible",
        "model": "test",
        "api_key": "unused",
    }
    path.write_text(yaml.safe_dump(cfg))
    c = TestClient(create_app(str(path)))
    root = make_topic(c)
    refs = []
    for i in (1, 2):
        pid = add(db, str(i), "Paper " + str(i), "Literal quote " + str(i))
        c.put(f"{root}/papers/{pid}", json={"choice": "keep"})
        eid, req = take(c, root, pid)
        refs.append({"id": eid, "quote": req["quote"]})
    calls = []

    class Model:
        def chat_json(self, messages, *, schema_hint=None):
            assert schema_hint["name"] == "review_evidence"
            inp = json.loads(messages[-1].content)
            calls.append(inp["stage"])
            if inp["stage"] == "map":
                r = inp["items"][0]
                return {
                    "claims": [
                        {
                            "text": r["title"],
                            "supports": [{"id": r["id"], "quote": r["quote"]}],
                        }
                    ]
                }
            return {
                "claims": [
                    {"text": "comparison", "supports": refs},
                    {
                        "text": "fake quote",
                        "supports": [{"id": refs[0]["id"], "quote": "absent"}],
                    },
                    {
                        "text": "invented study",
                        "supports": [{"id": 99, "quote": "something"}],
                    },
                ],
                "gaps": ["sample size?"],
            }

    monkeypatch.setattr(generate, "make_llm_client", lambda cfg: Model())
    submit(c, root, "llm")
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE kind='review_generate'")
    discovery.recover(db)
    assert discovery.run_one(db) and calls == ["map", "map", "reduce"]
    ver = root + "/versions/1"
    v = c.get(ver).json()
    assert [x["text"] for x in v["body"]["claims"]] == ["comparison"] and len(
        v["body"]["gaps"]
    ) == 3
    edit = {**v["body"], "etag": v["etag"]}
    bad = {
        **edit,
        "claims": [{"text": "forged", "supports": [{"id": 99, "quote": "no"}]}],
    }
    assert c.put(ver, json=bad).status_code == 409
    edit["claims"][0]["text"] = "Human revision"
    updated = c.put(ver, json=edit).json()
    assert v["etag"] != updated["etag"] and c.put(ver, json=edit).status_code == 409
    assert c.post(ver + "/publish", json={"etag": v["etag"]}).status_code == 409
    assert c.post(ver + "/publish", json={"etag": updated["etag"]}).is_success
    submit(c, root, "llm")
    cfg["llm"]["model"] = "changed"
    path.write_text(yaml.safe_dump(cfg))
    discovery.run_one(db)
    assert c.get(root + "/versions/2").json()["status"] == "failed"
    assert c.get(ver).json()["body"] == updated["body"]


def test_upgrade_feedback_history_requires_no_reimport(workspace):
    db, c = workspace
    root = make_topic(c)
    pid = add(db, "X", "Trial", "abstract")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO radar_feedback VALUES(1,?,'keep','2025-01-01')", (pid,)
        )
    store.init(db)
    store.init(db)
    hist = c.get(root + f"/papers/{pid}/history").json()["items"]
    assert len(hist) == 1 and hist[0]["created"] == "2025-01-01"
    assert c.get(root).json()["papers"][0]["choice"] == "keep"


def test_candidate_batch_preserves_radar_decisions_and_tracks_origin(workspace):
    db, c = workspace
    root = make_topic(c)
    _, ids = reference(db)
    c.put(
        f"{root}/papers/{ids[0]}", json={"choice": "skip", "reason": "method mismatch"}
    )
    batch = {"paper_ids": [ids[0], ids[1], ids[1]], "origin": "索引 v4 · 聚类 #2"}
    assert c.post(root + "/candidates", json=batch).json() == {
        "added": 1,
        "existing": 1,
    }
    assert c.post(root + "/candidates", json=batch).json()["added"] == 0
    items = {p["id"]: p for p in c.get(root).json()["papers"]}
    assert items[ids[0]]["reason"] == "method mismatch"
    assert (
        items[ids[1]]["choice"] == "pending"
        and items[ids[1]]["origin"] == batch["origin"]
    )
    assert (
        c.post(
            root + "/candidates", json={**batch, "paper_ids": [ids[2], 99999]}
        ).status_code
        == 404
    )
    assert len(c.get(root).json()["papers"]) == 2


def test_carry_edits_and_flag_retired_support(workspace):
    db, c = workspace
    root = make_topic(c)
    a, b = [add(db, k, k, "Acoustic evidence " + k) for k in ("A", "B")]
    for pid in (a, b):
        c.put(f"{root}/papers/{pid}", json={"choice": "keep"})
        take(c, root, pid)
    submit(c, root)
    discovery.run_one(db)
    url = root + "/versions/1"
    v = c.get(url).json()
    edit = {**v["body"], "etag": v["etag"], "gaps": ["Need common test set"]}
    edit["claims"][0]["text"] = "Editor interpretation"
    revised = c.put(url, json=edit).json()
    c.post(url + "/publish", json={"etag": revised["etag"]})
    submit(c, root)
    discovery.run_one(db)
    v2 = c.get(root + "/versions/2").json()
    assert (
        v2["input"]["continuation"]["version"] == 1
        and edit["claims"][0] in v2["body"]["claims"]
    )
    assert "Need common test set" in v2["body"]["gaps"]
    assert c.post(root + "/versions/2/publish", json={"etag": v2["etag"]}).is_success
    c.put(f"{root}/papers/{a}", json={"choice": "skip"})
    submit(c, root)
    discovery.run_one(db)
    v3 = c.get(root + "/versions/3").json()
    assert edit["claims"][0] not in v3["body"]["claims"]
    assert any("Editor interpretation" in g for g in v3["body"]["gaps"])


def test_unpaged_text_and_exact_model_span(workspace, tmp_path):
    db, c = workspace
    p = tmp_path / "notes"
    p.mkdir()
    file = p / "paper.txt"
    file.write_text("Signals\nfrom two sources")
    scan_local(db, p)
    f = db.list_files()[0]
    parse_file_to_store(
        db, file_id=f["id"], paper_id=f["paper_id"], path=file, backend_name="simple"
    )
    rows = c.get(f"/v1/reviews/papers/{f['paper_id']}/sources").json()["items"]
    assert len(rows) == 1 and rows[0]["kind"] == "text" and rows[0]["page"] is None
    ref = generate.canonical_support(
        {"id": 4, "quote": "Signals from two"}, {4: ["Signals\nfrom two sources"]}
    )
    assert ref["quote"] == "Signals\nfrom two"


def test_reduce_does_not_accept_one_paper_as_comparison():
    class Model:
        def chat_json(self, messages, *, schema_hint):
            ids = schema_hint["schema"]["properties"]["claims"]["items"]["properties"][
                "evidence_ids"
            ]
            assert ids["minItems"] == 2
            return {
                "claims": [
                    {"text": "one study only", "evidence_ids": [1, 2]},
                    {"text": "cross-paper", "evidence_ids": [2, 3]},
                    {"text": "unknown evidence", "evidence_ids": [2, 42]},
                ],
                "gaps": [],
            }

    out = generate.call(
        Model(), "reduce", "Q", [], {1: ["A"], 2: ["B"], 3: ["C"]}, {1: 1, 2: 1, 3: 2}
    )
    assert [c["text"] for c in out["claims"]] == ["cross-paper"]
    assert [r["quote"] for r in out["claims"][0]["supports"]] == ["B", "C"]
    assert len(out["gaps"]) == 2
