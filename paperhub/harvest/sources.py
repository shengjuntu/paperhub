import os
import time
from dataclasses import asdict
from pathlib import Path

import requests
from confgrab.adapters.acl import ACLAnthologyAdapter
from confgrab.adapters.iclr import ICLROpenReviewAdapter
from confgrab.adapters.interspeech import InterspeechAdapter
from confgrab.adapters.neurips import NeurIPSOpenReviewAdapter
from confgrab.fetch import FetchClient
from litreview_runtime.arxiv_client import ArxivClient
from litreview_runtime.local_scan import SUPPORTED


def collection_scope(p):
    return f"{p['library_type']}/{p['library_id']}/collections/{p['collection']}"


class CustomOpenReview(ICLROpenReviewAdapter):
    def __init__(self, client, p):
        super().__init__(client, accepted_only=p["accepted_only"])
        self.venue = p["name"]
        self.template = p["code"]
        self.slug = p["venue"]

    def venue_id(self, year):
        return self.template.replace("{year}", str(year))

    def _note_to_record(self, note, *, year):
        record = super()._note_to_record(note, year=year, venue=self.slug)
        record.booktitle = self.venue
        record.extra["openreview_venueid"] = self.venue_id(year)
        return record


def adapter_for(p, client):
    venue = p["venue"]
    if p.get("platform") == "openreview":
        return CustomOpenReview(client, p)
    if p.get("platform") == "acl":
        return ACLAnthologyAdapter(client, venue=p["code"])
    if venue in ("acl", "naacl", "emnlp"):
        return ACLAnthologyAdapter(client, venue=venue.upper())
    if venue == "interspeech":
        return InterspeechAdapter(client)
    if venue not in ("iclr", "neurips"):
        raise ValueError("不支持的会议来源")
    cls = ICLROpenReviewAdapter if venue == "iclr" else NeurIPSOpenReviewAdapter
    return cls(client, accepted_only=p.get("accepted_only", False))


def zotero_get(session, url, headers, params):
    for attempt in range(3):
        r = session.get(
            url, headers=headers, params=params, timeout=30, allow_redirects=False
        )
        if r.status_code not in (429, 503) or attempt == 2:
            r.raise_for_status()
            if r.status_code not in (200, 304):
                raise ValueError(f"Zotero HTTP {r.status_code}")
            return r
        delay = int(r.headers.get("Retry-After", "5"))
        if delay > 60:
            raise ValueError(f"Zotero 限流，请在 {delay} 秒后重试")
        time.sleep(max(1, delay))


def zotero_pages(p, previous, info):
    scope = collection_scope(p)
    url = f"https://api.zotero.org/{scope}/items/top"
    headers = {"Zotero-API-Version": "3"}
    if token := os.environ.get("PAPERHUB_ZOTERO_API_KEY"):
        headers["Zotero-API-Key"] = token
    if previous is not None:
        headers["If-Modified-Since-Version"] = str(previous)
    start = 0
    version = None
    seen = set()
    with requests.Session() as session:
        while True:
            r = zotero_get(
                session,
                url,
                headers,
                {"limit": 100, "start": start, "sort": "dateAdded", "direction": "asc"},
            )
            if r.status_code == 304:
                if start or previous is None:
                    raise ValueError("Zotero 返回了意外的 304")
                info.update(version=previous, unchanged=True)
                return
            current = int(r.headers["Last-Modified-Version"])
            if version is not None and current != version:
                raise ValueError("收藏夹在分页期间发生更新，请重试以读取一致版本")
            version = info["version"] = current
            headers.pop("If-Modified-Since-Version", None)
            items = r.json()
            if not isinstance(items, list):
                raise ValueError("Zotero 返回的条目格式有误")
            for item in items:
                if item["key"] in seen:
                    raise ValueError("Zotero 分页包含重复条目，请重试")
                seen.add(item["key"])
                d = item["data"]
                if d.get("itemType") not in ("attachment", "note", "annotation"):
                    yield item["key"], d.get("title") or item["key"], item
            start += len(items)
            total = r.headers.get("Total-Results")
            if total is not None:
                if info.get("total", int(total)) != int(total) or start > int(total):
                    raise ValueError("Zotero 分页条数与来源总数不一致")
                info["total"] = int(total)
            if total is not None and start < int(total) and not items:
                raise ValueError("收藏夹分页提前结束")
            if (total is not None and start >= int(total)) or (
                total is None and len(items) < 100
            ):
                return
            if rest := r.headers.get("Backoff"):
                time.sleep(int(rest))


def discover(p, info, previous=None):
    if "mirror_root" in p:
        raise ValueError("请在论文采集里重新选择本地目录")
    source = p["source"]
    if source == "zotero":
        yield from zotero_pages(p, previous, info)
    elif source == "local":
        root = Path(p["root"]).expanduser().resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"找不到目录 {root}")

        def fail(exc):
            raise exc

        folders = info.setdefault("directories", [])
        excluded = {os.path.normcase(s) for s in p.get("excluded", [])}
        for directory, dirs, files in os.walk(root, onerror=fail):
            dirs[:] = [
                d
                for d in dirs
                if os.path.normcase((Path(directory) / d).relative_to(root).as_posix())
                not in excluded
                and not (Path(directory) / d).is_symlink()
                and not getattr((Path(directory) / d), "is_junction", lambda: False)()
                and (Path(directory) / d).resolve().is_relative_to(root)
            ]
            rel = Path(directory).relative_to(root).as_posix()
            folders.append("" if rel == "." else rel)
            if not p["recursive"]:
                dirs.clear()
            for name in files:
                path = Path(directory) / name
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or not path.resolve().is_relative_to(root)
                ):
                    continue
                if p.get("pdf_only") and path.suffix.lower() != ".pdf":
                    continue
                if path.suffix.lower() in SUPPORTED:
                    yield str(path), name, {"path": str(path)}
    elif source == "conference":
        client = FetchClient()
        try:
            adapter = adapter_for(p, client)
            if isinstance(adapter, ACLAnthologyAdapter):
                adapter.staged = info.get("staged", {})
            for record in adapter.iter_papers(p["year"]):
                yield record.paper_id, record.title or record.paper_id, record.to_dict()
        finally:
            client.session.close()
    else:
        start = 0
        client = ArxivClient()
        lo = p["first"].replace("-", "") + "0000"
        hi = p["last"].replace("-", "") + "2359"
        query = f"cat:{p['category']} AND submittedDate:[{lo} TO {hi}]"
        while True:
            page = client.search(
                search_query=query,
                start=start,
                max_results=100,
                sort_by="submittedDate",
                sort_order="ascending",
            )
            if page.total_results is None:
                raise ValueError("arXiv 返回结果缺少总数")
            if info.get("total", page.total_results) != page.total_results:
                raise ValueError("arXiv 分页期间结果总数发生变化，请重试")
            info["total"] = page.total_results
            for paper in page.papers:
                if paper.source_id == "api/errors" or paper.title.lower() == "error":
                    raise ValueError(paper.abstract)
                yield paper.source_id, paper.title, asdict(paper)
            start += len(page.papers)
            if start >= page.total_results:
                return
            if not page.papers:
                raise ValueError(f"arXiv 分页提前结束 {start}/{page.total_results}")
            time.sleep(3)
