import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3

from fastapi.testclient import TestClient
import fitz

from litreview_runtime.local_scan import scan_one
from paperhub.harvest import worker, store, ingest
from paperhub.discovery import store as discovery
from paperhub.cli import main
from paperhub.server import create_app
from paperhub.vault import evidence

V = "/v1/vault"


def make(path, text="Speech recognition benchmark"):
    path.parent.mkdir(exist_ok=True, parents=True)
    with fitz.open() as d:
        d.new_page().insert_text((25, 55), text)
        d.set_metadata({"title": "Research metadata", "creationDate": "D:20150201000000"})
        d.save(path)
    return path.read_bytes()


def create(c, root, **data):
    res = c.post(V + "/sources", json=dict(root=str(root), **data))
    assert res.status_code == 201, res.text
    return res.json()["id"]


def rescan(db, c, sid=None):
    uri = V + "/scan" + (f"?sid={sid}" if sid else "")
    ids = c.post(uri).json()["jobs"]
    assert c.post(uri).json()["jobs"] == ids
    for job in ids:
        assert worker.run_one(db)
        run = c.get(f"/v1/harvest/jobs/{job}").json()
        assert run["status"] == "success", run
    return ids


def test_dedup_multiple_devices_tree_and_manifest(workspace, tmp_path):
    db, c = workspace
    r1 = tmp_path / "下载 #1"
    r2 = tmp_path / "其他"
    f = r1 / "人工智能" / "语音" / "Whisper.PDF"
    b = make(f)
    os.utime(f, (1630454450, 1630454450))
    (r1 / "空文件夹").mkdir()
    r2.mkdir()
    (r2 / "another name.pdf").write_bytes(b)
    (r2 / "notes.txt").write_text("ignored")
    sid = create(c, r1, name="Downloads", device="office")
    other = create(c, r2, name="书库")
    assert c.post(V + "/sources", json={"root": str(r1)}).status_code == 422
    assert c.post(V + "/sources", json={"root": str(db.path.parent)}).status_code == 422
    assert c.post(V + "/sources", json={"root": str(tmp_path / "absent")}).status_code == 422
    rescan(db, c)
    while discovery.run_one(db):
        pass
    rescan(db, c)
    stats = c.get(V + "/sources").json()["stats"]
    assert stats["locations"] == 2 and stats["documents"] == 1 and stats["confirmed"] == 0
    assert len(list((db.path.parent / "raw" / "pdf").rglob("*.pdf"))) == 1
    dirs = c.get(V + "/browse", params={"sid": sid, "folder": ""}).json()
    assert {d["rel"] for d in dirs["directories"]} == {"人工智能", "空文件夹"}
    item = c.get(V + "/browse", params={"sid": sid, "folder": "人工智能/语音"}).json()["items"][0]
    assert item["copies"] == 2 and item["original"] == str(f) and item["device"] == "office"
    assert item["evidence"]["original_modified_at"].startswith("2021-09-01")
    assert item["downloaded"] is None and item["meta"]["pdf"]["title"] == "Research metadata"
    assert c.get(V + "/browse?versions=true").json()["total"] == 2
    export = [json.loads(x) for x in c.get(V + "/manifest").text.splitlines()]
    assert sum(d["type"] == "acquisition" for d in export) == 2
    assert {d["rel"] for d in export if d["type"] == "acquisition"} == {
        "人工智能/语音/Whisper.PDF",
        "another name.pdf",
    }
    assert list((db.path.parent / "raw" / "acquisitions").glob("*.jsonl"))
    assert not Path(item["storage_path"]).is_absolute()
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM paper_files").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM paper_parse_runs").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.get("/v1/discovery/search?q=benchmark").json()["total"] == 1
    assert c.get(V + "/browse", params={"sid": other, "q": "another"}).json()["total"] == 1
    shutil.rmtree(r1)
    shutil.rmtree(r2)
    assert c.get(f"/v1/files/{item['file_id']}/pdf").content == b
    assert c.get(f"{V}/events/{item['id']}/pdf").content == b
    assert c.get("/v1/inbox?view=ready").json()["total"] == 1
    from paperhub.reviews import evidence as review

    src = {"file_id": item["file_id"], "sha256": item["sha"], "revision": "archived"}
    digest = review.archive_pdf(db, src, "")
    assert review.archived_pdf(db, digest).read_bytes() == b
    assert not review.pdf_dir(db).exists()


def test_replacement_history_and_relocation(workspace, tmp_path):
    db, c = workspace
    folder = tmp_path / "first"
    f = folder / "Article.pdf"
    a = make(f)
    sid = create(c, folder, auto_index=False)
    rescan(db, c)
    original = c.get(V + "/browse").json()["items"][0]
    b = make(f, "Newer acoustic version")
    rescan(db, c)
    assert c.get(V + "/browse").json()["total"] == 1
    assert c.get(V + "/browse?versions=true").json()["total"] == 2
    assert c.get(f"{V}/events/{original['id']}/pdf").content == a
    assert c.get(f"/v1/files/{original['file_id']}/pdf").content == b
    next_root = tmp_path / "archive"
    folder.rename(next_root)
    assert (
        c.put(
            f"{V}/sources/{sid}", json=dict(root=str(next_root), name="Moved", auto_index=False)
        ).status_code
        == 200
    )
    rescan(db, c)
    assert c.get(V + "/browse?versions=true").json()["total"] == 3
    assert c.get(V + "/sources").json()["stats"]["documents"] == 2
    assert c.get(V + "/browse").json()["items"][0]["root"] == str(next_root)
    copy = tmp_path / "备用工作区"
    main(["--config", str(db.path.parent / "paperhub.yaml"), "snapshot", str(copy)])
    shutil.rmtree(next_root)
    db.path.parent.rename(tmp_path / "offline")
    move = tmp_path / "moved #linux"
    copy.rename(move)
    fresh = TestClient(create_app(str(move / "paperhub.yaml")))
    assert fresh.get(V + "/sources").json()["items"][0]["enabled"] == 0
    assert fresh.get(f"/v1/files/{original['file_id']}/pdf").content == b
    assert fresh.get(f"{V}/events/{original['id']}/pdf").content == a
    parsed = fresh.post("/v1/local/parse-file", json={"file_id": original["file_id"]})
    assert parsed.status_code == 200 and parsed.json()["chunk_count"] > 0


def test_schedule_and_overlaps(workspace, tmp_path):
    db, c = workspace
    base = tmp_path / "papers"
    make(base / "nested" / "paper.pdf")
    top = create(c, base, minutes=5, auto_index=False, recursive=False)
    lower = create(c, base / "nested", auto_index=False)
    rescan(db, c)
    assert c.get(V + "/sources").json()["stats"]["locations"] == 1
    c.post(f"{V}/sources/{top}/enabled?enabled=false")
    store.tick(db, now=2400000000)
    assert not worker.run_one(db)
    assert c.post(f"{V}/scan?sid={top}").status_code == 409
    c.put(
        f"{V}/sources/{top}", json={"root": str(base), "minutes": 5, "recursive": True, "auto_index": False}
    )
    c.post(f"{V}/sources/{top}/enabled?enabled=true")
    store.tick(db, now=2400000001)
    assert worker.run_one(db)
    assert c.get(V + "/sources").json()["stats"]["locations"] == 2
    assert c.get(f"{V}/browse?sid={lower}").json()["total"] == 1
    assert c.get(V + "/sources").json()["stats"]["documents"] == 1


def test_browser_download_history(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "download"
    a = root / "a.pdf"
    b = make(a)
    (root / "alias.pdf").write_bytes(b)
    history = tmp_path / "History"
    with sqlite3.connect(history) as h:
        h.execute("CREATE TABLE downloads(target_path,state,start_time,end_time,total_bytes,hash,referrer)")
        t = 13253932800000000
        for path, digest, state in [
            (a, hashlib.sha256(b).digest(), 1),
            (a, b"x" * 32, 1),
            (a, None, 2),
            (root / "alias.pdf", None, 1),
            (tmp_path / "not-mine.pdf", None, 1),
        ]:
            h.execute(
                "INSERT INTO downloads VALUES(?,?,?,?,?,?,?)",
                (str(path), state, t - 1000, t, len(b), digest, "https://example.com/p?a=private"),
            )
    sid = create(c, root, history=str(history), auto_index=False)
    rescan(db, c)
    rows = {x["rel"]: x for x in c.get(V + "/browse").json()["items"]}
    assert rows["a.pdf"]["downloaded"].startswith("2021-01-01")
    assert rows["alias.pdf"]["candidate"].startswith("2021")
    assert rows["alias.pdf"]["downloaded"] is None
    assert len(rows["a.pdf"]["evidence"]["browser_downloads"]) == 1
    exported = c.get(V + "/manifest").text
    assert "private" not in exported and "not-mine" not in exported
    c.put(f"{V}/sources/{sid}", json={"root": str(root), "auto_index": False})
    rescan(db, c)
    assert c.get(V + "/sources").json()["stats"]["confirmed"] == 1


def test_firefox_download_candidate(tmp_path):
    file = tmp_path / "论文 a.pdf"
    b = make(file)
    history = tmp_path / "places.sqlite"
    with sqlite3.connect(history) as h:
        h.executescript("""CREATE TABLE moz_annos(place_id,anno_attribute_id,content);
         CREATE TABLE moz_places(id,url);CREATE TABLE moz_anno_attributes(id,name);
         INSERT INTO moz_places VALUES(1,'https://example.org/paper.pdf');
         INSERT INTO moz_anno_attributes VALUES(1,'downloads/destinationFileURI'),(2,'downloads/metaData');""")
        h.execute("INSERT INTO moz_annos VALUES(1,1,?)", (file.as_uri(),))
        h.execute(
            "INSERT INTO moz_annos VALUES(1,2,?)",
            (json.dumps(dict(state=1, endTime=1609459200000, fileSize=len(b))),),
        )
    records = evidence.browser_records(str(history), str(tmp_path))
    info = {}
    evidence.match(info, records[os.path.normcase(str(file))], hashlib.sha256(b).hexdigest(), len(b))
    assert info["estimated_downloaded_at"].startswith("2021-01-01")
    assert "downloaded_at" not in info


def test_adopt_existing_and_failed_file(workspace, tmp_path):
    db, c = workspace
    good = tmp_path / "group" / "study.pdf"
    bad = tmp_path / "group" / "missing.pdf"
    b = make(good)
    make(bad, "other")
    scan_one(db, good, True)
    scan_one(db, bad, True)
    bad.unlink()
    assert c.get(V + "/sources").json()["stats"]["pending"] == 2
    job = c.post(V + "/adopt").json()["job_id"]
    assert worker.run_one(db)
    assert c.get(f"/v1/harvest/jobs/{job}").json()["status"] == "partial"
    item = c.get(V + "/browse").json()["items"][0]
    assert item["kind"] == "existing" and item["evidence"]["prior_registration"]["discovered_at"]
    assert c.get(V + "/sources").json()["stats"]["pending"] == 1
    good.unlink()
    assert c.get(f"/v1/files/{item['file_id']}/pdf").content == b


def test_remote_bytes_dedup_with_local(workspace, tmp_path, monkeypatch):
    from types import SimpleNamespace

    db, c = workspace
    file = tmp_path / "in" / "paper.pdf"
    b = make(file)
    create(c, file.parent, auto_index=False)
    rescan(db, c)
    local = c.get(V + "/browse").json()["items"][0]

    def dl(client, url, target):
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b)
        return SimpleNamespace(path=str(target), nbytes=len(b), sha256=hashlib.sha256(b).hexdigest())

    monkeypatch.setattr(ingest, "download_with_resume", dl)
    ingest.download_pdf(db, local["paper_id"], "arxiv", "abc", "v1", "https://example.org/abc.pdf", "arxiv")
    stats = c.get(V + "/sources").json()["stats"]
    assert stats["confirmed"] == 1 and stats["locations"] == 2 and stats["documents"] == 1
    assert len(list((db.path.parent / "raw").rglob("*.pdf"))) == 1
    assert c.get(V + "/browse").json()["items"][0]["evidence"]["download_started_at"]
    assert c.get("/v1/downloads/analysis").json()["by_browser"] == {"PaperHub": 1}
    assert c.get("/v1/hub/timeline?basis=downloads").json()["total"] == 1


def test_sync_endpoint_uses_managed_file(workspace, tmp_path):
    db, c = workspace
    f = tmp_path / "test" / "file.pdf"
    b = make(f)
    out = c.post("/v1/local/scan", json={"root": str(f.parent)})
    assert out.status_code == 200, out.text
    f.unlink()
    row = c.get(V + "/browse").json()["items"][0]
    assert c.get(f"/v1/files/{row['file_id']}/pdf").content == b


def test_excluded_directories_and_invalid_download(workspace, tmp_path):
    db, c = workspace
    base = tmp_path / "downloads"
    make(base / "keep" / "real.pdf")
    make(base / "keep" / "skip" / "exclude.pdf")
    (base / "ignored.crdownload").write_bytes(b"partial")
    (base / "error.pdf").write_bytes(b"<html>Error</html>")
    assert c.post(V + "/sources", json={"root": str(base), "excluded": ["../other"]}).status_code == 422
    sid = create(c, base, excluded=["keep\\skip"], auto_index=False)
    job = c.post(V + "/scan").json()["jobs"][0]
    assert worker.run_one(db)
    result = c.get(f"/v1/harvest/jobs/{job}").json()
    assert result["status"] == "partial" and result["found"] == 2 and result["failed"] == 1
    assert c.get(V + "/browse").json()["total"] == 1
    assert not c.get(V + "/browse", params={"sid": sid, "folder": "keep"}).json()["directories"]
    assert c.get(V + "/sources").json()["items"][0]["excluded"] == ["keep/skip"]
    assert not list((db.path.parent / "raw" / "staging").glob("*"))


def test_hash_integrity_on_rescan_and_history_conflicts(workspace, tmp_path):
    db, c = workspace
    base = tmp_path / "downloads"
    f = base / "old.pdf"
    original = make(f)
    create(c, base, auto_index=False)
    rescan(db, c)
    item = c.get(V + "/browse").json()["items"][0]
    blob = db.path.parent / item["storage_path"]
    blob.write_bytes(b"!" * len(original))
    rescan(db, c)
    assert blob.read_bytes() == original
    assert c.get(V + "/browse?versions=true").json()["total"] == 1
    info = {}
    evidence.match(
        info,
        [{"size": len(original), "end": "2020-01-01"}, {"size": len(original), "end": "2024-01-01"}],
        item["sha"],
        len(original),
    )
    assert info["time_source"] == "ambiguous"
    assert len(info["browser_downloads"]) == 2
    assert "downloaded_at" not in info and "estimated_downloaded_at" not in info


def test_replacing_one_of_two_locations_keeps_other_bytes(workspace, tmp_path):
    db, c = workspace
    a = tmp_path / "A"
    b = tmp_path / "B"
    original = make(a / "one.pdf")
    b.mkdir()
    (b / "two.pdf").write_bytes(original)
    create(c, a, auto_index=False)
    create(c, b, auto_index=False)
    rescan(db, c)
    new = make(a / "one.pdf", "Other content")
    rescan(db, c)
    records = c.get(V + "/browse").json()["items"]
    assert len(records) == 2
    assert len({r["file_id"] for r in records}) == 2
    for rec in records:
        expected = new if rec["rel"] == "one.pdf" else original
        assert c.get(f"/v1/files/{rec['file_id']}/pdf").content == expected


def test_updated_history_never_downgrades_verified_time(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "downloads"
    f = root / "asr.pdf"
    data = make(f)
    history = tmp_path / "History"
    with sqlite3.connect(history) as h:
        h.execute("CREATE TABLE downloads(target_path,state,end_time,total_bytes,hash)")
        h.execute(
            "INSERT INTO downloads VALUES(?,1,13253932800000000,?,?)",
            (str(f), len(data), hashlib.sha256(data).digest()),
        )
    create(c, root, history=str(history), auto_index=False)
    rescan(db, c)
    with sqlite3.connect(history) as h:
        h.execute("UPDATE downloads SET end_time=end_time+86400000000, hash=NULL")
    rescan(db, c)
    rescan(db, c)
    item = c.get(V + "/browse").json()["items"][0]
    assert item["downloaded"].startswith("2021-01-01") and not item["candidate"]
    assert len(item["evidence"]["browser_downloads"]) == 2
    assert c.get(V + "/browse?versions=true").json()["total"] == 2
    make(f, "Replacement")
    rescan(db, c)
    assert c.get(V + "/browse").json()["items"][0]["downloaded"] is None


def test_incremental_skip_counts_queue_and_new_backdated_pdfs(workspace, tmp_path, monkeypatch):
    db, c = workspace
    root = tmp_path / "download"
    paths = [root / f"ASR {n}.pdf" for n in range(4)]
    for n, path in enumerate(paths):
        make(path, f"Speech {n}")
    sid = create(c, root, minutes=5, auto_index=False)
    rescan(db, c)
    opened = []
    original_open = Path.open

    def observe(path, *args, **kwargs):
        if path.suffix.lower() == ".pdf" and (not args or "r" in args[0]):
            opened.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    empty = rescan(db, c)[0]
    done = c.get(f"/v1/harvest/jobs/{empty}").json()
    assert done["found"] == done["done"] == done["skipped_pdf"] == 4
    assert not done["items"] and done["checked_pdf"] == 0 and not opened
    added = root / "nested" / "Older.PDF"
    make(added, "Old timestamps must not hide new files")
    os.utime(added, (1000000000, 1000000000))
    opened.clear()  # Exclude the test fixture reading back the bytes it just wrote.
    store.tick(db, now=2400000000)
    assert worker.run_one(db)
    assert [f for f in opened if f.is_relative_to(root)] == [added]
    src = c.get(V + "/sources").json()["items"][0]
    assert src["checked_pdf"] == 1 and src["skipped_pdf"] == 4 and src["locations"] == 5
    opened.clear()
    j = c.post(f"{V}/scan?sid={sid}&full=true").json()["jobs"][0]
    assert worker.run_one(db)
    results = c.get(f"/v1/harvest/jobs/{j}").json()
    assert results["checked_pdf"] == 5 and results["skipped_pdf"] == 0
    assert set(paths + [added]) <= set(opened)
    assert c.get(V + "/browse?versions=true").json()["total"] == 5
    opened.clear()
    assert c.post("/v1/local/scan", json={"root": str(root)}).status_code == 200
    assert not opened


def test_incremental_repairs_missing_blob_and_detects_replacement(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "papers"
    original = root / "same.pdf"
    data = make(original)
    create(c, root, auto_index=False)
    rescan(db, c)
    old = c.get(V + "/browse").json()["items"][0]
    blob = db.path.parent / old["storage_path"]
    blob.unlink()
    rescan(db, c)
    assert blob.read_bytes() == data
    st = original.stat()
    new = data.replace(b"Research metadata", b"Replaced metadata")
    assert data != new and len(data) == len(new)
    tmp = tmp_path / "another.pdf"
    tmp.write_bytes(new)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    tmp.replace(original)
    rescan(db, c)
    current = c.get(V + "/browse").json()["items"][0]
    assert current["sha"] == hashlib.sha256(new).hexdigest()
    assert c.get(f"{V}/events/{old['id']}/pdf").content == data


def test_upgrade_080_and_deferred_parse_after_skipped_scan(workspace, tmp_path, monkeypatch):
    db, c = workspace
    root = tmp_path / "papers"
    make(root / "file.pdf", "phonetics")
    sid = create(c, root, auto_index=False)
    rescan(db, c)
    with db.connect() as conn:
        conn.execute("DROP TABLE vault_checks")
    store.init(db)
    c.put(f"{V}/sources/{sid}", json={"root": str(root), "auto_index": True})

    def unexpected_read(*args, **kwargs):
        raise AssertionError("Unchanged PDF should not be opened again during upgrade")

    with monkeypatch.context() as m:
        m.setattr("paperhub.vault.files.record", unexpected_read)
        job = rescan(db, c)[0]
    assert c.get(f"/v1/harvest/jobs/{job}").json()["skipped_pdf"] == 1
    assert discovery.run_one(db)
    assert c.get("/v1/discovery/search?q=phonetics").json()["total"] == 1
    rescan(db, c)
    assert not discovery.run_one(db)
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM vault_checks").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM paper_parse_runs").fetchone()[0] == 1


def test_full_verify_rechecks_even_if_metadata_matches(workspace, tmp_path):
    from paperhub.vault.incremental import signature

    db, c = workspace
    root = tmp_path / "downloads"
    data = make(root / "asr.pdf")
    sid = create(c, root, auto_index=False)
    rescan(db, c)
    old = c.get(V + "/browse").json()["items"][0]
    blob = db.path.parent / old["storage_path"]
    blob.write_bytes(b"!" * len(data))
    # Simulate a volume unable to report a changed modification time or file ID.
    with db.connect() as conn:
        conn.execute("UPDATE vault_checks SET managed=?", (signature(blob.stat()),))
    rescan(db, c)
    assert blob.read_bytes() != data
    assert c.post(f"{V}/scan?sid={sid}&full=true").status_code == 202
    assert worker.run_one(db)
    assert blob.read_bytes() == data
    assert c.get(V + "/sources").json()["items"][0]["full_scan"] == 1
