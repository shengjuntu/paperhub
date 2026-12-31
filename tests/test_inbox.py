from unittest.mock import patch

import fitz
from paperhub.harvest.worker import run_one


def source(root, suffix, section="ASR"):
    key = f"paper{suffix}_interspeech"
    page = f"https://www.isca-archive.org/interspeech_2024/{key}.html"
    return dict(
        key=key,
        title="Speech paper " + suffix,
        session=section,
        page_url=page,
        pdf_url=page[:-5] + ".pdf",
    )


def sample_pdf(root, key, nested=False):
    target = root / ("Papers/ASR" if nested else "PDFs") / (key + ".pdf")
    target.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as doc:
        doc.new_page().insert_text(
            (20, 60), "The source used in the test is " + key + "."
        )
        doc.save(target)
    return target


def inbox(client, **query):
    r = client.get("/v1/inbox", params=query)
    assert r.is_success, r.text
    return r.json()


def test_mirror_parameter_is_rejected(workspace):
    db,c=workspace
    assert c.post("/v1/harvest/jobs",json={"source":"conference","mirror_root":"/not-used"}).status_code==422
    assert inbox(c)["total"]==0


def test_selection_state_topic_and_stale_repair(workspace, tmp_path):
    db, c = workspace
    root = tmp_path / "Interspeech2024"
    root.mkdir()
    a, b = source(root, "a"), source(root, "b", "Speaker")
    records=[(r["key"],r["title"],dict(venue="interspeech",year=2024,paper_id=r["key"],title=r["title"],
                pdf_url=r["pdf_url"],html_url=r["page_url"],extra=dict(session=r["session"]))) for r in (a,b)]
    with patch("paperhub.harvest.sources.discover", return_value=iter(records)):
        resp=c.post("/v1/harvest/jobs",json=dict(source="conference",venue="interspeech",year=2024))
        assert resp.is_success and run_one(db)
    selected = inbox(c, year=2024, session="Speaker")["items"][0]["id"]

    def update(action, **extras):
        return c.post(
            "/v1/inbox/actions",
            json=dict(paper_ids=[selected], action=action, **extras),
        )

    assert update("star").is_success and update("read").is_success
    assert (
        inbox(c, view="starred")["total"] == 1 and inbox(c, view="unread")["total"] == 1
    )
    assert not c.post(
        "/v1/inbox/actions", json=dict(action="unstar", paper_ids=[selected, 999])
    ).is_success
    assert inbox(c, view="starred")["total"] == 1
    tid = c.post("/v1/discovery/topics", json={"name": "Speaker"}).json()["id"]
    assert (
        update("topic", topic=tid).is_success and update("topic", topic=tid).is_success
    )
    assert c.get(f"/v1/reviews/topics/{tid}").json()["papers"][0]["choice"] == "keep"
    assert (
        len(
            c.get(f"/v1/reviews/topics/{tid}/papers/{selected}/history").json()["items"]
        )
        == 1
    )
    assert update("unread").is_success and update("unstar").is_success
    j = c.post("/v1/inbox/repair", json=dict(year=2024, session="Speaker")).json()
    assert (
        j["count"] == 1
        and c.post("/v1/inbox/repair", json=dict(year=2024, session="Speaker")).json()
        == j
    )
    p = sample_pdf(root, b["key"])
    db.upsert_paper_file(
        paper_id=selected,
        path=str(p),
        file_type="pdf",
        sha256=None,
        size_bytes=p.stat().st_size,
        ctime=None,
        mtime=None,
    )
    with patch(
        "requests.sessions.Session.request",
        side_effect=AssertionError("already on disk"),
    ):
        assert run_one(db)
    assert c.get("/v1/harvest/jobs/" + str(j["job_id"])).json()["status"] == "success"
    assert (
        c.post("/v1/inbox/repair", json=dict(year=2024, session="Speaker")).json()[
            "count"
        ]
        == 0
    )
    assert inbox(c, year=2024, view="missing")["total"] == 1


