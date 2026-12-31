from contextlib import closing
import shutil

import fitz
import pytest

from litreview_runtime.models import Paper
from paperhub.discovery import changes, groups, index, store
from paperhub.harvest import worker
from paperhub.server import create_app
from paperhub.storage import readonly
from fastapi.testclient import TestClient

API = "/v1/discovery"


def put(db, key, text):
    return db.upsert_paper(
        Paper("local", str(key), "", text, "matching benchmark", [], None, [], None, None, None, None)
    )[0]


def seed(db, n=20):
    for i in range(n):
        put(db, i, ("acoustic waveform speech" if i % 2 else "ocean climate satellite") + f" task{i}")


def run(db, c, endpoint="/index", status="success", **params):
    answer = c.post(API + endpoint, json=params)
    assert answer.status_code == 202, answer.text
    jid = answer.json()["job_id"]
    assert store.run_one(db)
    job = c.get(f"{API}/jobs/{jid}").json()
    assert job["status"] == status, job
    return job["result"] or {}


def state(c):
    return c.get(API + "/index-state").json()


def policy(c, pct, enabled=True):
    r = c.post(API + "/cluster-policy", json={"threshold_percent": pct, "automatic": enabled})
    assert r.status_code == 200, r.text
    return r.json()


def terms(path):
    with closing(readonly(path)) as c:
        return {
            t: [tuple(r) for r in c.execute("SELECT * FROM " + t + " ORDER BY 1,2")]
            for t in ["terms", "postings", "docstats"]
        } | {k: v for k, v in index.meta(c).items() if k in ("N", "total_tokens", "avgdl")}


def test_delta_matches_rebuild_after_edit_delete_and_metadata_change(workspace):
    db, c = workspace
    seed(db)
    policy(c, 100)
    first = run(db, c)
    path = index.edition(db)
    assert first["trained"] == 20
    put(db, 1, "replacement rareword speech speech")
    put(db, 20, "new acoustic waveform")
    with db.connect() as cx:
        cx.execute("DELETE FROM papers WHERE source_id='2'")
        cx.execute("UPDATE papers SET published_at='1999-01-01' WHERE source_id='3'")
    delta = run(db, c)
    assert delta["indexed"] == 2 and delta["examined"] == 4 and delta["removed"] == 1
    assert delta["topics"]["added"] == 1 and delta["topics"]["model_job"] == first["index_job"]
    assert index.edition(db) == path and delta["documents"] == 20
    assert index.search_file(path, "task2")["total"] == 0
    assert index.search_file(path, "task3", year_to=1999)["total"] == 1
    before = index.search_file(path, "speech rareword")["results"]
    stats = terms(path)
    again = run(db, c, mode="rebuild")
    assert again["trained"] == again["assigned"] == 0 and again["topics"]["model_job"] == first["index_job"]
    assert index.edition(db) != path and again["topics"]["added"] == 1
    assert terms(index.edition(db)) == stats
    assert [(r["paper_id"], r["score"]) for r in before] == [
        (r["paper_id"], r["score"])
        for r in index.search_file(index.edition(db), "speech rareword")["results"]
    ]


def test_threshold_is_cumulative_and_model_is_independent(workspace, monkeypatch):
    db, c = workspace
    seed(db)
    policy(c, 10)
    first = run(db, c)
    path = index.edition(db)
    with closing(readonly(path)) as ro:
        old = dict(ro.execute("SELECT id,cluster FROM docs"))
    put(db, 101, "acoustic waveform sample")
    res = run(db, c)
    assert res["indexed"] == res["assigned"] == 1
    assert not res["cluster_job"] and res["topics"]["added"] == 1
    assert run(db, c)["indexed"] == 0
    put(db, 101, "satellite climate sample")
    assert run(db, c)["topics"]["added"] == 1
    put(db, 102, "ocean climate sample")
    last = run(db, c)
    assert last["cluster_job"] and last["topics"]["model_job"] == first["index_job"]
    assert last["topics"]["added"] == last["topics"]["trigger"] == 2
    with closing(readonly(path)) as ro:
        now = dict(ro.execute("SELECT id,cluster FROM docs"))
        assert all(now[k] == v for k, v in old.items())
    assert index.search_file(path, "sample")["total"] == 2
    before = terms(path)
    monkeypatch.setattr(index, "tokenize_stream", lambda *_: pytest.fail("refit tokenized text"))
    assert store.run_one(db)
    after = state(c)
    assert after["topics"]["model_job"] == last["cluster_job"]
    assert after["topics"]["baseline"] == 22 and after["topics"]["added"] == 0
    assert after["active"]["index_job"] == last["index_job"] and terms(path) == before
    assert not store.run_one(db)


def test_settings_survive_restart_and_can_trigger_or_pause(workspace):
    db, c = workspace
    for bad in [0, -1, 100.1, 0.005, 1.001]:
        assert c.post(API + "/cluster-policy", json={"threshold_percent": bad}).status_code == 422
    policy(c, 12.25)
    seed(db)
    run(db, c)
    fresh = TestClient(create_app(db_path_arg=str(db.path)))
    assert state(fresh)["policy"]["threshold_percent"] == 12.25
    assert state(c)["topics"]["trigger"] == 3
    put(db, 100, "acoustic waveform")
    assert not run(db, c)["cluster_job"]
    assert policy(c, 5)["job_id"]
    assert store.run_one(db)
    assert state(c)["topics"]["baseline"] == 21
    policy(c, 50, False)
    put(db, 101, "climate ocean future")
    paused = run(db, c)
    assert paused["topics"]["pending"] == 1 and paused["cluster_mode"] == "paused"
    assert index.search_file(index.edition(db), "future")["results"][0]["cluster"] is None
    assert policy(c, 50)["job_id"]
    assert store.run_one(db)
    assert state(c)["topics"]["pending"] == 0
    assert index.search_file(index.edition(db), "future")["results"][0]["cluster"] is not None


def test_timestamp_backfill_duplicate_and_out_of_order_pdfs(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "Input"
    root.mkdir()
    f = root / "audio.pdf"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((22, 55), "acoustic phoneme speech")
        pdf.save(f)
    assert c.post("/v1/vault/sources", json={"root": str(root)}).status_code == 201

    def scan():
        assert c.post("/v1/vault/scan").status_code == 202
        assert worker.run_one(db)

    scan()
    assert store.run_one(db)
    with db.connect() as cx:
        before = changes.clock(cx)
        cx.execute("UPDATE vault_events SET downloaded='2013-01-01T02:30:00+00:00'")
        cx.execute("UPDATE paper_files SET mtime='2001-01-01T00:00:00+00:00'")
        assert changes.clock(cx) == before
    shutil.copyfile(f, root / "same.pdf")
    scan()
    assert not store.run_one(db)
    assert state(c)["topics"]["added"] == 0
    assert state(c)["changed"] == 0
    with db.connect() as cx:
        cx.execute("UPDATE paper_pages SET text='acoustic recognition corrected' WHERE page_no=1")
    assert state(c)["changed"] == 1
    assert run(db, c)["indexed"] == 1
    assert index.search_file(index.edition(db), "corrected")["total"] == 1
    assert state(c)["topics"]["added"] == 0


def test_failed_delta_retries_and_failed_clustering_keeps_search(workspace, monkeypatch):
    db, c = workspace
    seed(db)
    first = run(db, c)
    path = index.edition(db)
    before = terms(path)
    put(db, 1, "editedcontent speech")
    with monkeypatch.context() as m:

        def fail(*a):
            raise RuntimeError("test interruption")

        m.setattr(index, "add_terms", fail)
        run(db, c, status="failed")
    assert terms(path) == before and state(c)["changed"] == 1
    with monkeypatch.context() as m:
        m.setattr(groups, "assign", fail)
        result = run(db, c)
        assert result["cluster_error"] and result["topics"]["pending"] == 1
    assert index.search_file(path, "editedcontent")["total"] == 1
    before = terms(path)
    run(db, c, "/recluster", status="failed", clusters=100)
    assert terms(path) == before and state(c)["topics"]["model_job"] == first["index_job"]
    assert run(db, c)["assigned"] == 1 and not state(c)["topics"]["pending"]


def test_snapshotted_changes_are_not_lost_while_building(workspace, monkeypatch):
    db, c = workspace
    seed(db)
    policy(c, 100)
    run(db, c)
    put(db, 80, "acoustic firstchange")
    original = index.add_terms

    def concurrent(*args):
        put(db, 81, "acoustic aftersnapshot")
        return original(*args)

    with monkeypatch.context() as m:
        m.setattr(index, "add_terms", concurrent)
        assert run(db, c)["indexed"] == 1
    assert state(c)["changed"] == 1
    assert run(db, c)["indexed"] == 1
    assert index.search_file(index.edition(db), "aftersnapshot")["total"] == 1
    assert state(c)["changed"] == 0


def test_multiple_root_batches_merge_without_parsing_paused_source(workspace, tmp_path):
    db, c = workspace
    for i in range(3):
        root = tmp_path / f"input{i}"
        root.mkdir()
        with fitz.open() as pdf:
            pdf.new_page().insert_text((22, 55), f"acoustic publishedyear{i}")
            pdf.save(root / f"study{i}.pdf")
        assert (
            c.post("/v1/vault/sources", json={"root": str(root), "auto_index": i != 1}).status_code == 201
        )
    assert len(c.post("/v1/vault/scan").json()["jobs"]) == 3
    for i in range(3):
        assert worker.run_one(db)
        assert store.run_one(db) == (i == 2)
    assert not store.run_one(db)
    with db.connect() as cx:
        assert cx.execute("SELECT count(*) FROM jobs WHERE kind='search_build'").fetchone()[0] == 1
    assert state(c)["active"]["fulltext"] == 2
    assert state(c)["pending"] == 1
    assert index.search_file(index.edition(db), "publishedyear1")["total"] == 0


def test_delayed_refit_rechecks_changed_policy_and_ignores_old_clock(workspace):
    db, c = workspace
    seed(db)
    previous = run(db, c)["topics"]["model_job"]
    put(db, 99, "acoustic speech update")
    assert run(db, c)["cluster_job"]
    policy(c, 50)
    assert store.run_one(db)
    assert state(c)["topics"]["model_job"] == previous
    assert state(c)["topics"]["added"] == 1
    with db.connect() as cx:
        cx.execute("UPDATE papers SET created_at='1970-01-01',last_seen_at='1997-01-01'")
    assert state(c)["changed"] == 0


def test_unseen_vocabulary_waits_for_refit_and_search_stays_available(workspace):
    db, c = workspace
    seed(db)
    policy(c, 100)
    run(db, c)
    db.upsert_paper(
        Paper("local", "testnew", "", "xyzunknown quercuspine", "", [], None, [], None, None, None, None)
    )
    info = run(db, c)
    assert info["topics"]["unassigned"] == 1 and info["topics"]["added"] == 1
    assert index.search_file(index.edition(db), "xyzunknown")["results"][0]["cluster"] is None
    assert run(db, c, "/recluster")["topics"]["unassigned"] == 0
    assert index.search_file(index.edition(db), "xyzunknown")["results"][0]["cluster"] is not None


def test_copy_has_independent_incremental_index(workspace, tmp_path):
    from litreview_runtime.db import LitReviewDB

    db, c = workspace
    seed(db)
    policy(c, 100)
    run(db, c)
    original = index.edition(db)
    target = tmp_path / "copy of workspace"
    shutil.copytree(db.path.parent, target)
    other = LitReviewDB(target / db.path.name)
    store.init(other)
    other_client = TestClient(create_app(db_path_arg=str(other.path)))
    assert index.edition(other) != original
    put(other, 400, "acoustic uniqueinsecondcopy")
    assert run(other, other_client)["indexed"] == 1
    assert index.search_file(index.edition(other), "uniqueinsecondcopy")["total"] == 1
    assert index.search_file(original, "uniqueinsecondcopy")["total"] == 0
