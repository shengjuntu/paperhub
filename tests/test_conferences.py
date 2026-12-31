"""Exercise conference endpoints through an actual workspace and a local HTTP download."""

import io
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import fitz
import openpyxl
import pytest
from confgrab.fetch import FetchClient

from paperhub import reading
from paperhub.harvest import conferences, lists, sources, store, worker

BASE = "/v1/harvest/conferences"
JOBS = "/v1/harvest/jobs"


def upload(client, text, confirm="", fmt="csv", **kwargs):
    params = {"name": "Acoustic Systems", "year": 2025, "fmt": fmt, "confirm": confirm}
    return client.post(
        BASE + "/import",
        params={**params, **kwargs},
        headers={"Content-Type": "application/octet-stream"},
        content=text.encode() if isinstance(text, str) else text,
    )


def submit(client, body, **kwargs):
    summary = upload(client, body, **kwargs).json()
    assert not summary["invalid"]
    return upload(client, body, summary["digest"], **kwargs).json()["job_id"]


@pytest.mark.parametrize(
    ("fmt", "data"),
    [
        ("csv", "标题,PDF链接,分会场\n论文,https://example.org/1.pdf,专题"),
        ("tsv", "title\tpdf_url\n论文\thttps://example.org/1.pdf"),
        (
            "bib",
            "@inproceedings{one, title={论文},author={Li and Wang},pdf={https://example.org/1.pdf}}",
        ),
        (
            "ris",
            "TY  - CONF\nTI  - 论文\nAU  - Wang\nL1  - https://example.org/1.pdf\nER  - \n",
        ),
        (
            "json",
            '{"papers":[{"title":"论文","authors":["Li","Wang"],"pdf_url":"https://example.org/1.pdf"}]}',
        ),
        ("txt", "https://example.org/1.pdf\n"),
        ("xlsx", None),
    ],
)
def test_formats(fmt, data):
    if data is None:
        buf = io.BytesIO()
        wb = openpyxl.Workbook()
        wb.active.append(["title", "pdf_url"])
        wb.active.append(["论文", "https://example.org/1.pdf"])
        wb.save(buf)
        body = buf.getvalue()
    else:
        body = data.encode()
    _, preview = lists.parse(body, fmt, 2025)
    assert preview["linked"] == 1
    assert preview["sample"][0]["title"] == ("1.pdf" if fmt == "txt" else "论文")


def test_list_preview_conflicts_duplicate_reimport_and_filter(workspace):
    db, client = workspace
    header = "paper_id,title,session,pdf_url\n"
    bad = header + "1,A,X,\n1,B,Y,\n2,,B,file:///private.pdf\n3,C,,http://127.0.0.1\n"
    d = upload(client, bad).json()
    assert d["valid"] == 1 and d["invalid"] == 3
    assert upload(client, bad, d["digest"]).status_code == 422
    text = header + "1,Hello,X,\n2,World,Y,\n2,World,Y,\n"
    preview = upload(client, text).json()
    assert preview["duplicates"] == 1
    assert upload(client, text + "3,Third,,\n", preview["digest"]).status_code == 422
    assert not client.get(BASE).json()["editions"]
    jid = submit(client, text)
    assert upload(client, text, preview["digest"]).status_code == 422
    assert worker.run_one(db)
    assert client.get(f"{BASE}/{jid}").json()["metadata"] == 2
    new = submit(client, header + "1,Hello,,https://example.org/a.pdf\n3,New,Y,\n")
    worker.run_one(db)
    assert new != jid
    assert len(client.get(BASE).json()["editions"]) == 1
    report = client.get(f"{BASE}/{new}?mode=no_url").json()
    assert (report["found"], report["no_url"], report["total"]) == (3, 2, 2)
    assert client.get(f"/v1/inbox?conference_job={new}&session=X").json()["total"] == 1
    assert client.get("/v1/inbox").json()["total"] == 3
    other = submit(client, text, year=2026)
    worker.run_one(db)
    assert client.get(f"/v1/inbox?conference_job={other}").json()["total"] == 2
    assert len(client.get(BASE).json()["editions"]) == 2
    assert client.get("/v1/inbox").json()["total"] == 5


def test_custom_source_preview_real_adapter_and_isolation(workspace, monkeypatch):
    db, c = workspace
    data = {
        "name": "Sample",
        "platform": "openreview",
        "code": "Sample.org/2024/Research",
    }
    v = c.post(BASE + "/venues", json=data).json()
    assert v["code"] == "Sample.org/{year}/Research"
    assert c.post(BASE + "/venues", json=data).status_code == 409
    assert (
        c.post(BASE + "/venues", json={**data, "code": "file:///x"}).status_code == 422
    )
    assert (
        c.post(
            JOBS, json={"source": "conference", "venue": "custom-" + "0" * 20}
        ).status_code
        == 422
    )
    called = []

    def fake(self, url, params):
        called.append(params)
        notes = [
            {
                "id": str(i),
                "content": {
                    "title": {"value": str(i)},
                    "venueid": {"value": "Sample.org/2025/Research"},
                },
            }
            for i in range(12)
        ]
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"notes": notes},
        )

    monkeypatch.setattr(FetchClient, "api_get", fake)
    req = {
        "source": "conference",
        "venue": v["slug"],
        "year": 2025,
        "accepted_only": True,
    }
    assert len(c.post(BASE + "/preview", json=req).json()["sample"]) == 10
    assert not c.get(BASE).json()["editions"]
    assert called[0]["invitation"] == "Sample.org/2025/Research/-/Accepted_Submission"
    jid = c.post(JOBS, json=req).json()["job_id"]
    assert c.post(f"{BASE}/{jid}/pause").status_code == 202
    worker.recover(db)
    assert not worker.run_one(db)
    assert c.post(JOBS, json=req).json()["job_id"] == jid
    assert c.post(f"{BASE}/{jid}/resume").status_code == 202
    assert worker.run_one(db)
    assert c.get(f"{BASE}/{jid}").json()["metadata"] == 12
    assert c.post(f"{BASE}/{jid}/pause").status_code == 409
    assert not c.get("/v1/inbox").json()[
        "editions"
    ]  # Never make a non-ISCA record Interspeech.
    acl = c.post(
        BASE + "/venues", json={"name": "EACL", "platform": "acl", "code": "eacl"}
    ).json()
    with db.connect() as conn:
        p = conferences.resolve(conn, {"venue": acl["slug"]})
        assert sources.adapter_for(p, None).venue == "EACL"


def test_running_pause_end_to_end_using_http_range(workspace, monkeypatch):
    db, c = workspace
    pdf = b"%PDF-1.4\n" + b"x" * 300000 + b"\n%%EOF\n"
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            header = self.headers.get("Range")
            calls.append(header)
            offset = int(header[6:-1]) if header else 0
            self.send_response(206 if offset else 200)
            self.send_header("Content-Length", str(len(pdf) - offset))
            self.send_header("ETag", '"v1"')
            if offset:
                self.send_header(
                    "Content-Range", f"bytes {offset}-{len(pdf) - 1}/{len(pdf)}"
                )
            self.end_headers()
            if not offset:
                time.sleep(0.56)
            self.wfile.write(pdf[offset:])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def discover(*args):
        yield (
            "a",
            "One",
            {
                "venue": "ICLR",
                "year": 2025,
                "title": "One",
                "pdf_url": f"http://127.0.0.1:{server.server_port}/a.pdf",
            },
        )

    monkeypatch.setattr(sources, "discover", discover)
    jid = c.post(
        JOBS,
        json={
            "source": "conference",
            "venue": "iclr",
            "year": 2025,
            "download_pdf": True,
        },
    ).json()["job_id"]
    url = f"{BASE}/{jid}"
    try:
        t = Thread(target=worker.run_one, args=(db,))
        t.start()
        for _ in range(150):
            info = c.get(url).json()
            if info["live"].get("phase") == "download" and calls:
                break
            time.sleep(0.01)
        assert info["metadata"] == 1 and info["ready"] == 0
        assert c.post(url + "/pause").status_code == 202
        t.join(5)
        assert c.get(url).json()["status"] == "paused"
        worker.recover(db)
        assert not worker.run_one(db)
        assert c.post(url + "/resume").status_code == 202
        monkeypatch.setattr(
            sources, "discover", lambda *_: pytest.fail("should not re-enumerate")
        )
        worker.run_one(db)
        assert calls == [None, "bytes=65536-"]
        d = c.get(url).json()
        assert (d["ready"], d["downloaded"], d["failed"]) == (1, 1, 0)
    finally:
        server.shutdown()
        server.server_close()


def test_scope_failure_repair_reuse_and_corruption(workspace, monkeypatch):
    db, c = workspace
    body = "paper_id,title,pdf_url,session\n1,Alpha,https://example.org/a.pdf,X\n2,Beta,https://example.org/b.pdf,X\n3,Gamma,https://example.org/c.pdf,Y\n4,Delta,,Y\n"
    calls = []

    def fetch(self, request, **kwargs):
        import requests

        name = request.url.rsplit("/", 1)[1]
        calls.append(name)
        if name == "a.pdf" and calls.count(name) == 1:
            raise ValueError("Simulated connection failure")
        with fitz.open() as doc:
            doc.new_page().insert_text((40, 75), "Evidence for a test paper " + name)
            data = doc.tobytes()
        res = requests.Response()
        res.status_code = 200
        res.url = request.url
        res.raw = io.BytesIO(data)
        res.headers["Content-Length"] = str(len(data))
        return res

    monkeypatch.setattr(lists.PublicAdapter, "send", fetch)
    from confgrab.downloader import download_with_resume
    from tenacity import stop_after_attempt

    monkeypatch.setattr(download_with_resume.retry, "stop", stop_after_attempt(1))
    jid = submit(c, body)
    url = f"{BASE}/{jid}"
    worker.run_one(db)
    assert c.get(url).json()["ready"] == 0
    assert c.post(url + "/repair?session=Z").status_code == 409
    c.post(url + "/repair?session=X")
    assert c.post(url + "/repair").status_code == 409
    worker.run_one(db)
    d = c.get(url + "?mode=failed").json()
    assert (
        d["ready"] == 1
        and d["failed"] == 1
        and d["no_url"] == 1
        and len(d["items"]) == 1
    )
    assert sorted(calls) == ["a.pdf", "b.pdf"]
    c.post(url + "/repair")
    worker.run_one(db)
    assert sorted(calls) == ["a.pdf", "a.pdf", "b.pdf", "c.pdf"]
    d = c.get(url).json()
    assert (d["ready"], d["metadata"], d["downloaded"], d["no_url"]) == (3, 4, 3, 1)
    while reading.run_one(db):
        pass
    assert c.get(url).json()["readable"] == 3
    with db.connect() as conn:
        rec = conn.execute(
            "SELECT managed_rel FROM paper_files ORDER BY id LIMIT 1"
        ).fetchone()
    disk = db.path.parent / rec[0]
    disk.write_bytes(b"?" * disk.stat().st_size)
    c.post(url + "/repair")
    worker.run_one(db)
    assert len(calls) == 5 and calls[-1] == "b.pdf"
    jid = submit(c, body, download_pdf=True)
    worker.run_one(db)
    d = c.get(f"{BASE}/{jid}").json()
    assert d["reused"] == 3 and d["downloaded"] == 0 and len(calls) == 5
    assert d["missing"] == d["no_url"] == 1


def test_pause_requested_survives_worker_crash(workspace):
    db, c = workspace
    jid = submit(c, "title\nSample\n")
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (jid,))
    conferences.control(db, jid, "pause")
    worker.recover(db)
    assert not worker.run_one(db)
    assert store.jobs(db, jid)[0]["status"] == "paused"
    conferences.control(db, jid, "resume")
    assert worker.run_one(db)


def test_interrupted_discovery_keeps_previous_catalogue(workspace, monkeypatch):
    db, c = workspace
    req = {"source": "conference", "venue": "interspeech", "year": 2025}

    def sample(*args):
        yield (
            "a",
            "Paper",
            {
                "venue": "Interspeech",
                "year": 2025,
                "title": "Paper",
                "extra": {"session": "ASR"},
            },
        )

    monkeypatch.setattr(sources, "discover", sample)
    first = c.post(JOBS, json=req).json()["job_id"]
    worker.run_one(db)
    second = c.post(JOBS, json=req).json()["job_id"]

    def interrupt(*args):
        conferences.control(db, second, "pause")
        yield from sample()

    monkeypatch.setattr(sources, "discover", interrupt)
    worker.run_one(db)
    assert c.get(f"{BASE}/{second}").json()["status"] == "paused"
    conferences.control(db, second, "resume")
    monkeypatch.setattr(sources, "discover", lambda *_: iter(()))
    worker.run_one(db)
    assert c.get(f"{BASE}/{second}").json()["status"] == "failed"
    assert [x["id"] for x in c.get(BASE).json()["editions"]] == [second, first]
    monkeypatch.setattr(sources, "discover", sample)
    store.retry(db, second)
    worker.run_one(db)
    assert [x["id"] for x in c.get(BASE).json()["editions"]] == [second]
    assert c.get(f"{BASE}/{second}").json()["metadata"] == 1
    assert c.get("/v1/inbox").json()["total"] == 1
