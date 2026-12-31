"""Reader integration with a real SQLite workspace and small local PDFs."""

import hashlib

import fitz
from test_downloads import T, add, history
from test_vault import create, rescan

from paperhub import reading
from paperhub.discovery import store as discovery


def pdf(path, title, second="", metadata=None):
    with fitz.open() as doc:
        if metadata:
            doc.set_metadata({"title": metadata})
        page = doc.new_page()
        if title:
            page.insert_text((40, 50), "Interspeech 2025", fontsize=10)
            page.insert_text((40, 85), title, fontsize=19)
            if second:
                page.insert_text((40, 107), second, fontsize=19)
            page.insert_text((40, 145), "Emily Smith, John Smith", fontsize=11)
            page.insert_text((40, 189), "Abstract", fontsize=12)
            page.insert_text((40, 214), "A small study of robust acoustic recognition.")
            doc.new_page().insert_text(
                (40, 50), "Experimental results on a held-out sample."
            )
        doc.save(path)
    return path.read_bytes()


def test_queue_without_index_and_old_titles(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "download"
    root.mkdir()
    source = root / "a (1).pdf"
    title = "Learning Speech Representations"
    content = pdf(source, title, "from Context", "Microsoft Word - old.doc")
    (root / "another-name.pdf").write_bytes(content)
    create(c, root, auto_index=False)
    rescan(db, c)
    assert c.get("/v1/inbox/progress").json()["pending"] == 1
    assert c.get("/v1/inbox").json()["items"][0]["title"] == "正在识别标题…"
    assert reading.run_one(db)
    row = c.get("/v1/inbox?q=Context").json()["items"][0]
    assert row["title"] == title + " from Context" and row["parse_status"] == "success"
    assert "held-out" in c.get(f"/v1/inbox/{row['id']}/reader?page=2").json()["text"]
    rescan(db, c)
    assert not reading.run_one(db)
    with db.connect() as con:
        con.execute("DELETE FROM reading_tasks")
        con.execute(
            "UPDATE papers SET title='a (1)',raw_json=json_remove(raw_json,'$.reading_title')"
        )
    reading.install(db)
    assert reading.run_one(db)
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM paper_parse_runs").fetchone()[0] == 1
        assert con.execute("SELECT title FROM papers").fetchone()[0] == row["title"]


def test_index_waits_for_reader_and_preserves_curated_title(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "download"
    root.mkdir()
    pdf(root / "1234.pdf", "Incorrect Candidate Heading")
    create(c, root, auto_index=True)
    rescan(db, c)
    with db.connect() as con:
        con.execute("UPDATE papers SET title='Curated Title'")
    assert not discovery.run_one(db, background=True)
    assert reading.run_one(db)
    assert discovery.run_one(db, background=True)
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM paper_parse_runs").fetchone()[0] == 1
        assert con.execute("SELECT title FROM papers").fetchone()[0] == "Curated Title"
    assert c.get("/v1/discovery/search?q=acoustic").json()["total"] == 1


def test_crash_empty_and_bad_files_do_not_block(workspace, tmp_path, monkeypatch):
    db, c = workspace
    root = tmp_path / "download"
    root.mkdir()
    for name in ("first", "second", "third"):
        pdf(root / (name + ".pdf"), "")
    create(c, root, auto_index=False)
    rescan(db, c)
    with db.connect() as con:
        fid = con.execute("SELECT min(file_id) FROM reading_tasks").fetchone()[0]
        con.execute(
            "UPDATE reading_tasks SET state='running',attempts=3 WHERE file_id=?",
            (fid,),
        )
    reading.recover(db)
    with monkeypatch.context() as m:

        def fail(*a, **kw):
            raise ValueError("damaged file")

        m.setattr(reading, "parse_file_to_store", fail)
        assert reading.run_one(db)
    assert reading.run_one(db)
    assert not reading.run_one(db)
    status = c.get("/v1/inbox/progress").json()
    assert status["pending"] == 0 and status["failed"] == 2
    assert c.get("/v1/discovery/reading-queue?state=empty").json()["total"] == 1
    assert c.get("/v1/discovery/reading-queue?state=failed").json()["total"] == 2


def test_inbox_verified_time_and_missing_fallback(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "download"
    root.mkdir()
    f = root / "download.pdf"
    raw = pdf(f, "A Study of Download Times")
    pdf(root / "other.pdf", "A Second Paper on Synchronization")
    create(c, root, auto_index=False)
    rescan(db, c)
    add(
        c,
        history(
            tmp_path / "browser" / "History",
            [(f, T, raw, 1, hashlib.sha256(raw).digest())],
        ),
        "Chrome",
    )
    response = c.get("/v1/inbox?basis=auto&period=2021-01&tz=Asia/Shanghai").json()
    assert (
        response["total"] == 1 and response["items"][0]["date_source"] == "downloaded"
    )
    assert response["days"]["2021-01-01"] == 1
    response = c.get("/v1/inbox?basis=downloaded&tz=UTC").json()
    assert response["days"] == {"unknown": 1, "2020-12-31": 1}
    assert c.get("/v1/inbox?basis=auto&tz=Invalid").status_code == 422
    assert c.get("/v1/inbox?period=2025-1").status_code == 422


def test_queue_cannot_publish_a_superseded_pdf(workspace, tmp_path, monkeypatch):
    db, c = workspace
    root = tmp_path / "download"
    root.mkdir()
    f = root / "paper.pdf"
    pdf(f, "First Version of a Title")
    create(c, root, auto_index=False)
    rescan(db, c)
    parse = reading.parse_file_to_store

    def replace(**kw):
        f.unlink()
        pdf(f, "Second Version of a Title")
        rescan(db, c)
        return parse(db, **kw)

    with monkeypatch.context() as m:
        m.setattr(reading, "parse_file_to_store", lambda db, **kw: replace(**kw))
        assert reading.run_one(db)
    assert reading.run_one(db)
    assert not reading.run_one(db)
    assert c.get("/v1/inbox").json()["items"][0]["title"] == "Second Version of a Title"
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM paper_parse_runs").fetchone()[0] == 1


def test_installed_parser_and_automatic_fallback(workspace, tmp_path, monkeypatch):
    import json

    from litreview_runtime.extract.pdf_parse.liteparse_backend import LiteParseBackend

    db, c = workspace
    root = tmp_path / "download"
    root.mkdir()
    pdf(root / "unknown.pdf", "A Real Title on Page One")
    create(c, root, auto_index=False)
    rescan(db, c)
    assert reading.run_one(db)
    with db.connect() as con:
        run = con.execute("SELECT * FROM paper_parse_runs").fetchone()
        assert run["backend"] == reading.default_backend()
        assert run["status"] == "success"
        if run["backend"] == "liteparse":
            blocks = json.loads(
                con.execute(
                    "SELECT blocks_json FROM paper_pages WHERE page_no=1"
                ).fetchone()[0]
            )
            assert any("bbox" in b and b["text"] for b in blocks)
    pdf(root / "second.pdf", "A Reliable Backup for Local Extraction")
    rescan(db, c)

    def broken_backend(*args):
        raise RuntimeError("parser not usable")

    monkeypatch.setattr(reading, "default_backend", lambda: "liteparse")
    monkeypatch.setattr(LiteParseBackend, "_make_parser", broken_backend)
    assert reading.run_one(db)
    with db.connect() as con:
        last = con.execute("SELECT * FROM paper_parse_runs ORDER BY id DESC").fetchone()
        assert last["backend"] == "simple" and last["status"] == "success"
        assert json.loads(last["diagnostics_json"])["fallback_used"]
        assert db.get_file(last["file_id"])["last_backend"] == "simple"
