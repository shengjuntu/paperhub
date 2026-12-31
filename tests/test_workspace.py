"""Regression checks using only a throwaway local workspace, no external services."""

import os
from pathlib import Path

import fitz
from litreview_runtime.models import Paper

from paperhub.discovery import store, index
from paperhub.harvest import worker

DISC = "/v1/discovery"


def scan(db, client, root, prepare=True):
    response = client.post(
        "/v1/harvest/jobs", json={"source": "local", "root": str(root), "prepare_index": prepare}
    )
    assert response.status_code == 202, response.text
    assert worker.run_one(db)
    jid = response.json()["job_id"]
    status = client.get(f"/v1/harvest/jobs/{jid}").json()
    assert status["status"] == "success", status
    return jid


def test_fresh_routes_without_secondary_database(workspace):
    _, c = workspace
    assert c.get("/health").json()["version"] == "0.11.0"
    page = c.get("/")
    assert page.status_code == 200
    assert all(label in page.text for label in ("本地目录", "主题聚类", "论文时间线", "全文检索"))
    assert not any(label in page.text for label in ("接入旧", "旧论文库", "离线镜像", "mirror_root"))
    assert c.get(DISC + "/index-state").json()["state"] == "empty"
    for base in (DISC, "/v1/hub"):
        assert c.get(base + "/clusters").json() == {"ready": False, "clusters": []}
        assert c.get(base + "/search?q=acoustics").json()["total"] == 0
    assert c.get("/v1/hub/timeline").json()["timeline"] == []
    assert c.post(DISC + "/index", json={}).status_code == 409
    assert (
        c.post("/v1/harvest/jobs", json={"source": "conference", "mirror_root": "/archive"}).status_code
        == 422
    )


def test_local_scan_shared_index_rescan_and_replacement(workspace, tmp_path):
    db, c = workspace
    inputs = tmp_path / "论文 # 1" / "资料"
    inputs.mkdir(parents=True)
    pdf = inputs / "Article.PDF"
    with fitz.open() as doc:
        doc.new_page().insert_text((45, 80), "spectrogram acoustic models and transcription")
        doc.save(pdf)
    original = pdf.read_bytes()
    scan(db, c, inputs.parent)
    assert store.run_one(db)
    active = c.get(DISC + "/index-state").json()["active"]
    assert active["docs"] == active["clusters"] == active["fulltext"] == 1
    assert pdf.read_bytes() == original
    result = c.get(DISC + "/search?q=spectrogram").json()
    assert result["total"] == 1
    fid = result["results"][0]["file_id"]
    assert c.get(f"/v1/files/{fid}/pdf").content == original
    pid = result["results"][0]["paper_id"]
    group = c.get("/v1/hub/clusters").json()["clusters"][0]
    assert group["size"] == 1 and group["keywords"]
    members = c.get(DISC + f"/clusters/{group['id']}/members").json()
    assert members["edition_id"] == active["job"] and members["members"][0]["paper_id"] == pid
    scan(db, c, inputs.parent)
    with db.connect() as con:
        assert con.execute("SELECT count(*) FROM paper_parse_runs").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM jobs WHERE kind='search_build'").fetchone()[0] == 1
    with fitz.open() as doc:
        doc.new_page().insert_text((45, 80), "neural reconstruction using a convolutional encoder")
        doc.save(pdf)
    scan(db, c, inputs.parent)
    assert store.run_one(db)
    assert c.get(DISC + "/search?q=spectrogram").json()["total"] == 0
    assert c.get("/v1/hub/search?q=reconstruction").json()["total"] == 1
    assert c.get("/v1/hub/timeline").json()["total"] == 1


def test_dates_do_not_require_index_and_preserve_precision(workspace):
    db, c = workspace
    ids = []
    for i in range(3):
        ids.append(
            db.upsert_paper(
                Paper("local", str(i), "", f"Research {i}", "", [], None, [], None, None, None, None)
            )[0]
        )
    with db.connect() as con:
        for pid, date in zip(ids, ["2024", "2024-05", "invalid"]):
            con.execute(
                "UPDATE papers SET created_at='2021-01-01T10:00:00Z',published_at=? WHERE id=?", (date, pid)
            )
        for path, ts in (("a", "2022-12-31T22:00:00Z"), ("b", "2023-01-02T02:01:00+08:00")):
            con.execute(
                "INSERT INTO paper_files(paper_id,path,mtime,discovered_at) VALUES(?,?,?,?)",
                (ids[0], path, ts, ts),
            )
    url = "/v1/hub/timeline?"
    assert c.get(url + "granularity=week").json()["timeline"] == [{"period": "2020-W53", "count": 3}]
    detail = c.get(url + "granularity=week&period=2020-W53&page_size=2&page=2").json()
    assert detail["total"] == 3 and len(detail["items"]) == 1
    years = c.get(url + "basis=published&granularity=year").json()
    assert years["timeline"] == [{"period": "2024", "count": 2}] and years["missing"] == 1
    assert c.get(url + "basis=published&granularity=month").json()["missing"] == 2
    assert c.get(url + "basis=published&granularity=day").json()["total"] == 0
    modified = c.get(url + "basis=modified&granularity=day").json()
    assert modified["timeline"] == [{"period": "2023-01-01", "count": 1}] and modified["missing"] == 2
    assert c.get(url + "granularity=garbage").status_code == 422


def test_metadata_only_then_bulk_parse_and_pagination(workspace, tmp_path):
    db, c = workspace
    source = tmp_path / "corpus"
    source.mkdir()
    for i in range(4):
        f = source / f"Article_{i}.txt"
        f.write_text(f"说话人分离与语音识别 Acoustic measurements {i}.", encoding="utf-8")
        os.utime(f, (1700000000, 1700000000))
    scan(db, c, source, prepare=False)
    assert c.get(DISC + "/index-state").json()["pending"] == 4
    assert c.get("/v1/hub/timeline?basis=modified").json()["timeline"] == [{"period": "2023-11", "count": 4}]
    assert c.post(DISC + "/index", json={"clusters": 0}).status_code == 202
    assert store.run_one(db)
    assert c.get(DISC + "/clusters").json() == {"ready": True, "clusters": []}
    assert c.get(DISC + "/search?q=measurements").json()["total"] == 0
    scan(db, c, source)
    assert store.run_one(db)
    assert c.get(DISC + "/search", params={"q": "语音识别"}).json()["total"] == 4
    # Each text only differs by a single digit ignored by the tokenizer.
    assert [g["size"] for g in c.get(DISC + "/clusters").json()["clusters"]] == [4]
    assert c.post(DISC + "/index", json={"clusters": 1}).status_code == 202
    assert store.run_one(db)
    a, b = (c.get(DISC + f"/clusters/0/members?limit=2&page={p}").json() for p in [1, 2])
    assert a["total"] == b["total"] == 4
    assert len({r["paper_id"] for r in a["members"] + b["members"]}) == 4


def test_missing_or_invalid_index_can_be_rebuilt(workspace, tmp_path):
    db, c = workspace
    source = tmp_path / "inputs"
    source.mkdir()
    (source / "Acoustics.md").write_text("# Sound\nVibration", encoding="utf-8")
    scan(db, c, source)
    assert store.run_one(db)
    old = c.get(DISC + "/index-state").json()["active"]["job"]
    f = Path(index.edition(db))
    f.unlink()
    for broken in [False, True]:
        if broken:
            f.write_bytes(b"bad data" * 1000)
        assert c.get(DISC + "/index-state").json()["state"] == "missing"
        assert c.get(DISC + "/clusters").json()["clusters"] == []
        assert c.get(DISC + "/search?q=sound").json()["total"] == 0
    assert c.post(DISC + "/index", json={}).status_code == 202
    assert store.run_one(db)
    assert c.post(DISC + f"/editions/{old}/activate").status_code == 409
    assert c.get(DISC + "/index-state").json()["state"] == "ready"
    assert c.get(DISC + "/search?q=vibration").json()["total"] == 1


def test_manual_parse_and_lock(workspace, tmp_path):
    db, c = workspace
    source = tmp_path / "text"
    source.mkdir()
    (source / "One.txt").write_text("Acoustics and audio recognition", encoding="utf-8")
    with worker.workspace_lock(db.path) as first:
        assert first
        with worker.workspace_lock(db.path) as second:
            assert not second
    with worker.workspace_lock(db.path) as reacquired:
        assert reacquired
    scan(db, c, source, prepare=False)
    fid = c.get("/v1/files").json()["items"][0]["id"]
    result = c.post("/v1/local/parse-file", json={"file_id": fid})
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "success" and result.json()["chunk_count"] >= 1
    assert c.post(DISC + "/index", json={}).status_code == 202
    assert store.run_one(db)
    assert c.get(DISC + "/search?q=acoustics").json()["total"] == 1


def test_group_keywords_and_membership(workspace):
    db, c = workspace
    topics = ("speech acoustic transcription", "vision segmentation pixels")
    for group, topic in enumerate(topics):
        for i in range(4):
            title = f"Research benchmark study {topic} {i}"
            db.upsert_paper(
                Paper(
                    "local",
                    f"{group}.{i}",
                    "",
                    title,
                    "benchmark study " * 3,
                    [],
                    None,
                    [],
                    None,
                    None,
                    None,
                    None,
                )
            )
    assert c.post(DISC + "/index", json={"clusters": 2}).status_code == 202
    assert store.run_one(db)
    groups = c.get(DISC + "/clusters").json()["clusters"]
    assert [g["size"] for g in groups] == [4, 4]
    for g in groups:
        members = c.get(DISC + f"/clusters/{g['id']}/members").json()["members"]
        topic = next(x for x in topics if x in members[0]["title"])
        assert all(topic in m["title"] for m in members)
        assert g["keywords"][0] in topic.split()
