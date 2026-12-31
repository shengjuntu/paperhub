"""Recovery uses disposable SQLite profiles only. No real browser data is accessed."""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient
from test_vault import create, make, rescan

from paperhub.cli import main
from paperhub.server import create_app
from paperhub.vault import browsers, downloads

API = "/v1/downloads"
TL = "/v1/hub/timeline"
# 2020-12-31 16:15 UTC / 2021-01-01 00:15 Asia/Shanghai
T = 13253932800000000 - (8 * 60 - 15) * 60 * 1000000


def history(path, rows):
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path)) as h:
        h.executescript("""CREATE TABLE downloads(id INTEGER PRIMARY KEY, guid, target_path,
            state, start_time, end_time, total_bytes, hash, referrer);
            CREATE TABLE downloads_url_chains(id, chain_index, url)""")
        for i, (target, end, content, state, sha) in enumerate(rows, 1):
            h.execute(
                "INSERT INTO downloads VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    i,
                    str(i),
                    str(target),
                    state,
                    end - 100,
                    end,
                    len(content),
                    sha,
                    "https://someone:hidden@papers.org/source?secret=x",
                ),
            )
            h.executemany(
                "INSERT INTO downloads_url_chains VALUES(?,?,?)",
                [
                    (i, 1, "https://site.org/actual.pdf?secret=123#fragment"),
                    (i, 0, "https://redirect.org/file.pdf"),
                ],
            )
        h.commit()
    return path


def firefox(path, target, content):
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path)) as h:
        h.executescript("""CREATE TABLE moz_places(id,url);CREATE TABLE moz_annos(place_id,anno_attribute_id,content);
           CREATE TABLE moz_anno_attributes(id,name);
           INSERT INTO moz_anno_attributes VALUES(1,'downloads/destinationFileURI'),(2,'downloads/metaData');
           INSERT INTO moz_places VALUES(1,'https://site.org/paper.pdf?secret=hello'),(2,'https://a.org/bad');
           INSERT INTO moz_annos VALUES(2,1,'file:///D:/Download/fail.pdf'),(2,2,'bad json');""")
        h.execute("INSERT INTO moz_annos VALUES(1,1,?)", (target,))
        h.execute(
            "INSERT INTO moz_annos VALUES(1,2,?)",
            (json.dumps(dict(endTime=1609459200000, fileSize=len(content), state=1)),),
        )
        h.commit()
    return path


def add(c, path, browser="auto"):
    r = c.post(API + "/import", json={"path": str(path), "browser": browser})
    assert r.status_code == 200, r.text
    return r.json()


def test_renamed_duplicate_backup_timeline_and_migration(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "下载"
    pdf = root / "语音" / "Whisper.pdf"
    data = make(pdf)
    digest = hashlib.sha256(data).digest()
    (root / "alias.pdf").write_bytes(data)
    sid = create(c, root, auto_index=False)
    other = tmp_path / "elsewhere"
    make(other / "another.pdf", "other paper")
    sid2 = create(c, other, auto_index=False)
    rescan(db, c)
    original = r"D:\Download\paper.PDF"
    chrome = history(
        tmp_path / "备份 #1" / "History",
        [
            (original, T, data, 1, digest),
            (original, T - 1, data, 2, digest),
            ("bad.txt", T, data, 1, digest),
            ("unrelated.pdf", T, data, 1, b"x" * 32),
            (original, 0, data, 1, digest),
        ],
    )
    copy = tmp_path / "copy"
    shutil.copyfile(chrome, copy)
    edge = history(tmp_path / "Edge" / "History", [(original, T + 90000000000, data, 1, digest)])
    # No PDF (source or managed) is needed to recover the timeline.
    shutil.rmtree(root)
    raw = db.path.parent / "raw" / "pdf"
    raw.rename(raw.parent / "offline")
    r = add(c, chrome, "Chrome")
    assert (r["new"], r["confirmed"], r["completed"], r["unmatched"]) == (1, 1, 2, 1)
    assert add(c, copy)["new"] == 0
    assert add(c, chrome)["new"] == 0
    assert add(c, edge)["browser"] == "Edge"
    assert chrome.read_bytes() == copy.read_bytes()
    analysis = c.get(API + "/analysis").json()
    assert analysis["papers"] == 2 and analysis["counts"] == dict(
        confirmed=1, candidate=0, conflict=0, unknown=1
    )
    assert analysis["by_browser"] == dict(Chrome=1, Edge=1)
    assert c.get(API + f"/analysis?sid={sid2}").json()["events"] == 0
    assert c.get(API + "/analysis?q=alias").json()["papers"] == 1
    article = c.get(API + f"/analysis?sid={sid}").json()["items"][0]
    assert article["confirmed_events"] == 2
    detail = c.get(API + f"/papers/{article['paper_id']}")
    assert not any(word in detail.text for word in ["secret", "hidden", "fragment", "unrelated"])
    assert detail.json()["events"][0]["url"] == "https://site.org/actual.pdf"
    assert len(detail.json()["locations"]) == 2
    day = TL + "?granularity=day&basis="
    first = c.get(day + "downloaded").json()
    assert first["timeline"] == [dict(period="2020-12-31", count=1)]
    assert first["missing"] == 1
    assert c.get(day + "last_download").json()["timeline"] == [dict(period="2021-01-01", count=1)]
    assert c.get(day + "downloads").json()["total"] == 2
    assert c.get(day + "downloads&browser=Edge").json()["total"] == 1
    assert c.get(day + "downloaded&tz=Asia/Shanghai").json()["timeline"] == [
        dict(period="2021-01-01", count=1)
    ]
    row = c.get(day + "downloaded&tz=Asia/Shanghai&period=2021-01-01").json()["items"][0]
    assert row["date"] == "2021-01-01T00:15:00+08:00" and row["target"] == original
    assert c.get(day + "downloaded&tz=bad/bad").status_code == 422
    assert (
        c.get(TL + "?granularity=week&basis=downloaded&tz=Asia/Shanghai").json()["timeline"][0]["period"]
        == "2020-W53"
    )
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM download_events").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM vault_events").fetchone()[0] == 3
        assert not conn.execute("SELECT 1 FROM jobs WHERE kind='search_build'").fetchone()
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    (raw.parent / "offline").rename(raw)
    dest = tmp_path / "linux snapshot"
    main(["--config", str(db.path.parent / "paperhub.yaml"), "snapshot", str(dest)])
    for path in (chrome, copy, edge):
        path.unlink()
    new = TestClient(create_app(str(dest / "paperhub.yaml")))
    assert new.get(day + "downloads").json()["total"] == 2
    assert new.get("/v1/vault/browse").json()["items"][-1]["first_confirmed"].startswith("2020")


def test_candidates_never_silently_become_download_times(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "local"
    a = root / "speech.pdf"
    b = root / "xxx.pdf"
    data = make(a)
    other = make(b, "wrong version")
    make(root / "unknown.pdf", "missing")
    create(c, root, auto_index=False)
    rescan(db, c)
    ff = firefox(tmp_path / "places.sqlite", a.as_uri(), data)
    assert add(c, ff)["candidate"] == 1
    assert add(c, ff)["new"] == 0
    bad = history(tmp_path / "History", [(b, T, other, 1, b"a" * 32)])
    assert add(c, bad)["conflict"] == 1
    r = c.get(API + "/analysis?status=candidate").json()
    assert r["counts"] == dict(confirmed=0, conflict=1, candidate=1, unknown=1) and r["total"] == 1
    events = c.get(API + "/papers/" + str(r["items"][0]["paper_id"])).json()["events"]
    assert events[0]["method"] == "path_size" and events[0]["browser"] == "Firefox"
    assert events[0]["completed"].startswith("2021-01-01")
    assert c.get(TL + "?basis=downloads").json()["total"] == 0
    assert c.get(TL + "?basis=downloaded").json()["missing"] == 3
    assert c.get(API + "/analysis?status=unknown").json()["items"][0]["first_download"] is None
    assert c.get(API + "/analysis?status=conflict").json()["items"][0]["original"] == str(b)
    assert c.post(API + "/import", json={"path": str(a)}).status_code == 422
    assert c.post(API + "/import", json={"path": str(ff), "browser": "Edge"}).status_code == 422
    assert len(c.get(API + "/sources").json()["items"]) == 2


def test_windows_history_read_on_linux(workspace, tmp_path):
    db, c = workspace
    src = tmp_path / "win"
    data = make(src / "test.pdf")
    create(c, src, auto_index=False)
    rescan(db, c)
    with db.connect() as conn:
        conn.execute("UPDATE vault_events SET original=?", (r"D:\Download\语音 A.pdf",))
    ff = firefox(tmp_path / "places.sqlite", "file:///d:/download/%E8%AF%AD%E9%9F%B3%20a.pdf", data)
    assert add(c, ff)["candidate"] == 1
    assert c.get(API + "/papers/1").json()["events"][0]["method"] == "path_size"


def test_upgrade_preserves_legacy_records_once(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "download"
    a = root / "paper.pdf"
    data = make(a)
    digest = hashlib.sha256(data).digest()
    old = history(tmp_path / "History", [(a, T, data, 1, digest), (a, T + 1000, data, 1, digest)])
    create(c, root, auto_index=False, history=str(old))
    rescan(db, c)
    with db.connect() as conn:
        conn.executescript(
            "DROP TABLE time_evidence;DROP TABLE download_origins;DROP TABLE download_sources;"
            "DROP TABLE download_events;DROP TABLE download_migrations;"
        )
    downloads.init(db)
    downloads.init(db)
    assert add(c, old, "Chrome")["new"] == 0
    rescan(db, c)
    assert c.get(TL + "?basis=downloads").json()["total"] == 2
    assert c.get(API + "/analysis").json()["by_browser"] == {"Chrome": 2}


def test_profile_discovery_only_lists_files(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ["XDG_CONFIG_HOME", "LOCALAPPDATA", "APPDATA"]:
        monkeypatch.delenv(var, raising=False)
    import os

    paths = (
        [
            "AppData/Local/Google/Chrome/User Data/Profile 2/History",
            "AppData/Local/Microsoft/Edge/User Data/Default/History",
            "AppData/Roaming/Mozilla/Firefox/Profiles/abc/places.sqlite",
        ]
        if os.name == "nt"
        else [
            ".config/google-chrome/Profile 2/History",
            ".config/microsoft-edge/Default/History",
            ".mozilla/firefox/abc/places.sqlite",
        ]
    )
    for file in paths:
        p = tmp_path / file
        p.parent.mkdir(parents=True)
        p.touch()
    assert [r["browser"] for r in browsers.discover()] == ["Chrome", "Edge", "Firefox"]


def test_mime_type_without_extension_and_growing_library(workspace, tmp_path):
    db, c = workspace
    folder = tmp_path / "new"
    pdf = make(folder / "renamed.pdf")
    digest = hashlib.sha256(pdf).digest()
    hist = history(tmp_path / "backup", [(r"D:\Download\download", T, pdf, 1, digest)])
    with closing(sqlite3.connect(hist)) as h:
        h.execute("ALTER TABLE downloads ADD COLUMN mime_type TEXT DEFAULT 'application/pdf'")
        h.commit()
    first = add(c, hist, "Chrome")
    assert first["with_sha"] == 1 and first["unmatched"] == 1 and first["new"] == 0
    create(c, folder, auto_index=False)
    rescan(db, c)
    second = add(c, hist)
    assert second["browser"] == "Chrome" and second["new"] == 1
    assert c.get(API + "/analysis").json()["counts"]["confirmed"] == 1


def test_ambiguous_without_hash_is_not_verified(workspace, tmp_path):
    db, c = workspace
    folder = tmp_path / "new"
    a = make(folder / "a" / "paper.pdf", "aaa")
    b = make(folder / "b" / "paper.pdf", "bbb")
    size = max(len(a), len(b))
    for name, data in [("a", a), ("b", b)]:
        (folder / name / "paper.pdf").write_bytes(data.ljust(size, b" "))
    create(c, folder, auto_index=False)
    rescan(db, c)
    hist = history(tmp_path / "History", [(r"D:\Download\paper.pdf", T, b"x" * size, 1, None)])
    assert add(c, hist)["conflict"] == 1
    assert c.get(API + "/analysis").json()["counts"]["conflict"] == 2
    assert c.get(TL + "?basis=downloaded").json()["total"] == 0
