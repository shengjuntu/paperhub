"""Exercise the HTTP service and workers in a disposable workspace, with no external requests."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import build_opener, ProxyHandler, Request

import fitz


def run(root):
    directory = root / "测试论文 #1"
    directory.mkdir()
    pdf = directory / "Local study.PDF"
    with fitz.open() as doc:
        doc.new_page().insert_text((40, 70), "Acoustic measurements and speech recognition")
        doc.save(pdf)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    host = f"http://127.0.0.1:{port}"
    local = build_opener(ProxyHandler({}))

    def request(path, body=None):
        payload = json.dumps(body).encode() if body is not None else None
        req = Request(host + path, data=payload, headers={"Content-Type": "application/json"})
        with local.open(req, timeout=12) as r:
            return r.read()

    def api(path, body=None):
        return json.loads(request(path, body))

    work = root / "工作区 #2"
    subprocess.run([sys.executable, "-m", "paperhub.cli", "workspace", str(work)], check=True)
    env = dict(
        os.environ,
        PAPERHUB_HOST="127.0.0.1",
        PAPERHUB_PORT=str(port),
        PAPERHUB_CONFIG=str(work / "paperhub.yaml"),
        PYTHONUTF8="1",
    )
    proc = subprocess.Popen([sys.executable, "-m", "paperhub.server"], env=env)
    try:
        deadline = time.monotonic() + 60
        while True:
            if proc.poll() is not None:
                raise RuntimeError("PaperHub exited during startup")
            try:
                html = request("/")
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.3)
        assert b"0.10.0" in html
        assert not api("/v1/hub/clusters")["clusters"] and not api("/v1/hub/timeline")["total"]
        second = root / "归档"
        second.mkdir()
        original = pdf.read_bytes()
        other = second / "duplicate.pdf"
        other.write_bytes(original)
        for d in (directory, second):
            api("/v1/vault/sources", {"root": str(d), "auto_index": d == second})
        jobs = api("/v1/vault/scan", {})["jobs"]
        assert len(jobs) == 2
        job = jobs[-1]
        deadline = time.monotonic() + 100
        while True:
            state = api("/v1/discovery/index-state")
            if state["state"] == "ready":
                break
            if (state.get("latest") or {}).get("status") == "failed" or time.monotonic() > deadline:
                raise RuntimeError((state, api(f"/v1/harvest/jobs/{job}")))
            time.sleep(0.6)
        metrics = api("/v1/vault/sources")["stats"]
        assert metrics["locations"] == 2 and metrics["documents"] == 1
        pdf.unlink()
        other.unlink()
        hit = api("/v1/discovery/search?q=acoustic")["results"][0]
        assert request(f"/v1/files/{hit['file_id']}/pdf") == original
        group = api("/v1/discovery/clusters")["clusters"][0]["id"]
        assert api(f"/v1/discovery/clusters/{group}/members")["members"][0]["paper_id"] == hit["paper_id"]
        assert api("/v1/hub/timeline?basis=modified")["total"] == 1
        print(
            "OK - multiple sources, deduplication, managed PDF without originals, full text, clusters, members, timeline"
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if os.name == "nt":
            # On Windows terminate() bypasses lifespan. Workers stop at parent-pipe EOF.
            time.sleep(1.5)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="paperhub-smoke-") as folder:
        run(Path(folder))
