import json
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from confgrab import downloader
from confgrab.adapters.iclr import ICLROpenReviewAdapter
from confgrab.model import PaperRecord
from litreview_runtime.db import LitReviewDB
from litreview_runtime.models import Paper

from paperhub.harvest import ingest, sources, store, worker


@pytest.fixture
def db(tmp_path):
    db = LitReviewDB(tmp_path / "library.sqlite3")
    db.init()
    store.init(db)
    return db


def run(db, **params):
    jid = store.submit(db, store.Request(**params))
    assert worker.run_one(db)
    return store.jobs(db, jid)[0]


def rows(db, sql, args=()):
    with db.connect() as c:
        return [dict(row) for row in c.execute(sql, args)]


def test_resume_processing_and_local_fingerprint(db, tmp_path, monkeypatch):
    folder = tmp_path / "inputs"
    folder.mkdir()
    for name in ("one.md", "two.md"):
        (folder / name).write_text("title")
    req = store.Request(source="local", root=str(folder))
    jid = store.submit(db, req)
    assert store.submit(db, req) == jid
    worker.stage(db, jid, req.params())
    with db.connect() as c:
        c.execute("UPDATE jobs SET status='running' WHERE id=?", (jid,))
        row = c.execute("SELECT * FROM harvest_items WHERE job=? ORDER BY key LIMIT 1", (jid,)).fetchone()
    pid, action, pdf = ingest.process(db, jid, req.params(), row)
    with db.connect() as c:
        c.execute(
            "UPDATE harvest_items SET state='done',paper_id=?,action=?,pdf=? WHERE job=? AND key=?",
            (pid, action, pdf, jid, row["key"]),
        )
    with monkeypatch.context() as m:
        m.setattr(sources, "discover", lambda *_: pytest.fail("discovery replayed"))
        worker.recover(db)
        assert worker.run_one(db)
    assert store.jobs(db, jid)[0]["done"] == 2
    follow = run(db, **req.params())
    assert {
        r["action"] for r in rows(db, "SELECT action FROM harvest_items WHERE job=?", (follow["id"],))
    } == {"unchanged"}


def test_conference_metadata_then_files_and_selective_retry(db, monkeypatch):
    records = [
        PaperRecord(venue="ICLR", year=2024, paper_id=k, title=k, pdf_url="https://example.org/" + k)
        for k in ("first", "second")
    ]
    calls = []

    def download(client, url, target):
        calls.append(url.rsplit("/", 1)[1])
        if calls == ["first", "second"]:
            raise OSError("network interrupted")
        data = b"%PDF-1.4 test\n%%EOF"
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(target).write_bytes(data)
        return downloader.DownloadResult(target, sha256(data).hexdigest(), len(data))

    monkeypatch.setattr(ingest, "download_with_resume", download)
    monkeypatch.setattr(
        sources, "adapter_for", lambda *_: SimpleNamespace(iter_papers=lambda year: iter(records))
    )
    p = dict(source="conference", venue="iclr", year=2024)
    assert run(db, **p)["done"] == 2 and not calls
    partial = run(db, **p, download_pdf=True)
    assert partial["status"] == "partial" and partial["failed"] == 1
    assert [
        r["pdf"] for r in rows(db, "SELECT pdf FROM harvest_items WHERE job=? ORDER BY key", (partial["id"],))
    ] == ["ready", "failed"]
    store.retry(db, partial["id"])
    with monkeypatch.context() as m:
        m.setattr(sources, "discover", lambda *_: pytest.fail("successful enumeration replayed"))
        worker.run_one(db)
    assert store.jobs(db, partial["id"])[0]["status"] == "success"
    assert run(db, **p, download_pdf=True)["done"] == 2
    assert calls == ["first", "second", "second"]
    assert len(rows(db, "SELECT id FROM papers")) == len(rows(db, "SELECT id FROM paper_files")) == 2


def zotero_item(key, kind="journalArticle"):
    return {"key": key, "data": {"itemType": kind, "title": key, "dateAdded": "2025-01-06T15:00:00Z"}}


def test_zotero_snapshot_304_and_interrupted_pagination(db, monkeypatch):
    replies = []
    requests = []

    def replay(session, url, headers, params):
        assert url == "https://api.zotero.org/users/42/collections/ABCD2345/items/top"
        requests.append((dict(headers), params["start"]))
        code, version, total, items = replies.pop(0)
        return SimpleNamespace(
            status_code=code,
            headers={"Last-Modified-Version": str(version), "Total-Results": str(total)},
            json=lambda: items,
        )

    monkeypatch.setattr(sources, "zotero_get", replay)
    p = dict(source="zotero", library_id="42", collection="ABCD2345")
    replies.extend(
        [(200, 7, 3, [zotero_item("A"), zotero_item("note", "note")]), (200, 7, 3, [zotero_item("B")])]
    )
    assert run(db, **p)["done"] == 2

    def keys():
        return [r["key"] for r in rows(db, "SELECT key FROM zotero_seeds ORDER BY key")]

    assert keys() == ["A", "B"] and requests[-1][1] == 2
    replies.append((304, 7, 0, []))
    assert run(db, **p)["unchanged"] and keys() == ["A", "B"]
    assert requests[-1][0]["If-Modified-Since-Version"] == "7"
    replies.extend([(200, 8, 2, [zotero_item("C")]), (200, 9, 2, [zotero_item("D")])])
    failed = run(db, **p)
    assert failed["status"] == "failed" and not failed["enumerated"] and keys() == ["A", "B"]
    replies.append((200, 9, 1, [zotero_item("C")]))
    store.retry(db, failed["id"])
    worker.run_one(db)
    assert keys() == ["C"] and len(rows(db, "SELECT id FROM papers")) == 3


def test_arxiv_partial_feed_and_cross_source_identity(db, monkeypatch):
    def paper(key):
        return Paper(
            "arxiv",
            key,
            "v1",
            "Arxiv " + key,
            "official abstract",
            ["Author"],
            "cs.SD",
            ["cs.SD"],
            "2025-01-06",
            None,
            None,
            "https://arxiv.org/abs/" + key,
            doi="10/example" if key == "2501.00001" else None,
        )

    pages = [[paper("2501.00001")], []]

    def search(self, **kwargs):
        assert kwargs["search_query"] == "cat:cs.SD AND submittedDate:[202501060000 TO 202501062359]"
        return SimpleNamespace(papers=pages.pop(0), total_results=2)

    monkeypatch.setattr(sources.ArxivClient, "search", search)
    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    h = run(db, source="arxiv", first="2025-01-06", last="2025-01-06")
    assert h["status"] == "failed" and not rows(db, "SELECT id FROM papers")
    pages.append([paper("2501.00001"), paper("2501.00002")])
    store.retry(db, h["id"])
    worker.run_one(db)
    pid = rows(db, "SELECT id FROM papers WHERE doi='10/example'")[0]["id"]
    item = zotero_item("K")
    item["data"]["DOI"] = "10/example"

    def discover(params, info, previous):
        info["version"] = 1
        yield "K", "K", item

    monkeypatch.setattr(sources, "discover", discover)
    assert run(db, source="zotero", library_id="10", collection="ABCD2345")["status"] == "success"
    assert rows(db, "SELECT paper_id FROM zotero_seeds")[0]["paper_id"] == pid
    assert rows(db, "SELECT title FROM papers WHERE id=?", (pid,))[0]["title"] == "Arxiv 2501.00001"


def test_schedule_catches_up_to_last_complete_utc_day(db):
    p = store.Request(source="arxiv", first="2025-01-01", last="2025-01-01")
    with db.connect() as c:
        c.execute(
            "INSERT INTO harvest_schedules(params,hours,next_due) VALUES(?,24,0)", (json.dumps(p.params()),)
        )
    now = int(datetime(2025, 1, 17, 12, tzinfo=timezone.utc).timestamp())
    for i in range(4):
        store.tick(db, now + i)
    assert [(j["params"]["first"], j["params"]["last"]) for j in reversed(store.jobs(db))] == [
        ("2025-01-01", "2025-01-07"),
        ("2025-01-08", "2025-01-14"),
        ("2025-01-15", "2025-01-16"),
    ]


def test_openreview_blind_submissions_and_incomplete_pages():
    class Client:
        def api_get(self, url, params):
            is_blind = params.get("invitation", "").endswith("/Blind_Submission")
            notes = (
                [
                    {"id": k, "content": {"title": {"value": k}, "decision": {"value": decision}}}
                    for k, decision in [("keep", "Accept (poster)"), ("drop", "Reject")]
                ]
                if is_blind
                else []
            )
            return SimpleNamespace(
                status_code=200, raise_for_status=lambda: None, json=lambda: {"notes": notes}
            )

    adapter = ICLROpenReviewAdapter(Client(), accepted_only=True)
    assert [r.paper_id for r in adapter.iter_papers(2025)] == ["keep"]
    adapter.client.api_get = lambda *a, **kw: SimpleNamespace(
        status_code=200, raise_for_status=lambda: None, json=lambda: {"notes": [], "count": 2}
    )
    with pytest.raises(ValueError, match="分页提前结束"):
        list(adapter.iter_papers(2025))


def test_coverage_distinguishes_empty_success_from_failed_or_unrequested(db, monkeypatch):
    from datetime import date

    def discover(p, info, previous):
        if p["first"] == "2025-01-03":
            raise OSError("unavailable")
        info["total"] = 0
        return iter(())

    monkeypatch.setattr(sources, "discover", discover)
    for first, last in [(1, 2), (3, 3), (5, 7), (6, 8)]:
        run(db, source="arxiv", first=f"2025-01-{first:02}", last=f"2025-01-{last:02}")
    d = store.arxiv_coverage(db, "cs.SD", date(2025, 1, 1), date(2025, 1, 9))
    assert d["covered"] == [
        {"first": "2025-01-01", "last": "2025-01-02"},
        {"first": "2025-01-05", "last": "2025-01-08"},
    ]
    assert d["missing"] == [
        {"first": "2025-01-03", "last": "2025-01-04"},
        {"first": "2025-01-09", "last": "2025-01-09"},
    ]


@pytest.mark.parametrize("honor_range", [False, True])
def test_pdf_server_resume_or_restart(tmp_path, honor_range):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from confgrab.fetch import FetchClient

    pdf = b"%PDF-1.4\n" + b"content" * 12 + b"\n%%EOF"
    target = tmp_path / "p.pdf"
    Path(str(target) + ".part").write_bytes(pdf[:12])
    Path(str(target) + ".part.validator").write_text('"v1"')
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.headers.get("Range"), self.headers.get("If-Range")))
            self.send_response(206 if honor_range else 200)
            body = pdf[12:] if honor_range else pdf
            if honor_range:
                self.send_header("Content-Range", f"bytes 12-{len(pdf) - 1}/{len(pdf)}")
            self.send_header("ETag", '"v1"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = FetchClient()
    client.session.trust_env = False
    try:
        url = f"http://127.0.0.1:{server.server_port}/p"
        dl = downloader.download_with_resume(client, url, str(target))
        assert dl.sha256 == sha256(pdf).hexdigest() and target.read_bytes() == pdf
        assert received == [("bytes=12-", '"v1"')]
    finally:
        client.session.close()
        server.shutdown()
        thread.join()
        server.server_close()


def test_legacy_parquet_and_metadata_only_upgrade(tmp_path, monkeypatch):
    import pyarrow.parquet as pq
    from confgrab import pipeline

    p = dict(venue="ICLR", year=2025, title="Title", paper_id="same", pdf_url="https://example.org/same")
    adapter = SimpleNamespace(venue="ICLR", client=None, iter_papers=lambda year: [PaperRecord(**p)])
    downloads = []

    def download(client, url, path):
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.4")
        downloads.append(path)
        return downloader.DownloadResult(path, "sample", target.stat().st_size)

    monkeypatch.setattr(pipeline, "download_with_resume", download)
    for want in (False, True, True):
        pipeline.run(
            adapter, year=2025, out_dir=str(tmp_path), state_db=str(tmp_path / "state.db"), download_pdf=want
        )
    files = list(tmp_path.rglob("*.parquet"))
    snapshots = [pq.ParquetFile(f).read().to_pylist()[0] for f in files]
    assert len(files) == 3 and len(downloads) == 1
    assert sorted(x["status"] for x in snapshots) == ["ok", "ok", "skipped"]
    assert sum(x["pdf_path"] is not None for x in snapshots) == 2


def test_acl_event_and_publication_date(monkeypatch):
    from confgrab.adapters.acl import ACLAnthologyAdapter

    def fetch(url):
        if url.endswith("/events/"):
            return '<a href="/events/acl-2024/">ACL 2024</a><a href="/events/naacl-2024/">NAACL 2024</a><a href="/events/acl-2023/">ACL 2023</a>'
        if url.endswith("/events/acl-2024/"):
            return '<a href="/2024.acl-long.1/">paper</a><a href="/people/">people</a>'
        assert url.endswith("/2024.acl-long.1/")
        return '<meta name="citation_title" content="Title"><meta name="citation_publication_date" content="2024/8">'

    adapter = ACLAnthologyAdapter(SimpleNamespace(polite_get=lambda url: SimpleNamespace(text=fetch(url))))
    assert [(p.year, p.title) for p in adapter.iter_papers(2024)] == [(2024, "Title")]


