"""Normalize user-selected bibliographies without executing formulas or opening attachments."""

import csv
import hashlib
import io
import ipaddress
import json
import re
import socket
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

import requests

MAX_BYTES = 16 * 1024 * 1024
MAX_ROWS = 50000


def public_url(url):
    if not url:
        return ""
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    if (
        parts.scheme not in ("https", "http")
        or not host
        or parts.username is not None
        or "\\" in url
        or any(ch.isspace() for ch in url)
        or len(url) > 4096
        or host.endswith((".local", ".localhost", ".internal"))
        or host == "localhost"
        or parts.port not in (None, 80, 443)
    ):
        raise ValueError("请使用公开的 HTTP(S) 链接，不含登录信息")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or re.fullmatch(r"[0-9.]+", host):
            raise ValueError("请使用公开域名")
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("不能使用本机或内网地址")
    return url


class PublicAdapter(requests.adapters.HTTPAdapter):
    """Check each prepared request, including redirect targets."""

    def send(self, request, **kwargs):
        parts = urlsplit(public_url(request.url))
        for entry in socket.getaddrinfo(
            parts.hostname, parts.port or 443, type=socket.SOCK_STREAM
        ):
            addr = ipaddress.ip_address(entry[4][0])
            if not addr.is_global or addr.is_multicast:
                raise ValueError("不能下载内网地址")
        return super().send(request, **kwargs)


def tabular(rows):
    rows = iter(rows)
    header = next(rows, ())
    names = [str(x or "").strip().lower() for x in header]
    if len(names) > 128 or not any(names):
        raise ValueError("表头为空或超过 128 列")
    if len(set(filter(None, names))) != len(list(filter(None, names))):
        raise ValueError("存在重复列名")
    for row in rows:
        if any(x is not None and str(x).strip() for x in row):
            if len(row) > len(names):
                raise ValueError("数据列数超过表头，请检查分隔符和引号")
            yield dict(zip(names, row))


def records(data, fmt):
    if fmt == "xlsx":
        import openpyxl

        with ZipFile(io.BytesIO(data)) as z:
            if sum(x.file_size for x in z.infolist()) > 64 * 1024 * 1024:
                raise ValueError("Excel 解压后超过 64 MB")
        book = openpyxl.load_workbook(
            io.BytesIO(data), read_only=True, data_only=True, keep_links=False
        )
        try:
            sheet = book.worksheets[0]
            if (sheet.max_column or 0) > 128 or (sheet.max_row or 0) > MAX_ROWS + 1:
                raise ValueError("Excel 最多 128 列、5 万条数据")
            yield from tabular(sheet.values)
        finally:
            book.close()
        return
    text = data.decode("utf-8-sig").strip()
    if fmt in ("csv", "tsv"):
        yield from tabular(
            csv.reader(
                io.StringIO(text, newline=""),
                delimiter="\t" if fmt == "tsv" else ",",
                strict=True,
            )
        )
    elif fmt == "json":
        entries = json.loads(text)
        if isinstance(entries, dict):
            entries = entries.get("papers", entries.get("items"))
        if not isinstance(entries, list):
            raise ValueError("JSON 应为论文数组或包含 papers 数组")
        yield from entries
    elif fmt in ("bib", "bibtex"):
        import bibtexparser

        parser = bibtexparser.bparser.BibTexParser(
            ignore_nonstandard_types=False, interpolate_strings=False
        )
        entries = bibtexparser.loads(text, parser=parser).entries
        if len(entries) != len(
            re.findall(r"(?im)^\s*@(?!comment\b|string\b|preamble\b)\w+\s*[{(]", text)
        ):
            raise ValueError("BibTeX 条目不完整，请检查括号和字段格式")
        yield from entries
    elif fmt == "ris":
        import rispy

        entries = rispy.loads(text + "\n")
        if len(entries) != len(re.findall(r"(?m)^TY  -", text)):
            raise ValueError("RIS 记录不完整，请检查 TY 和 ER 标记")
        yield from entries
    elif fmt == "txt":
        for line in text.splitlines():
            if line.strip():
                yield {"pdf_url": line.strip()}
    else:
        raise ValueError("支持 CSV、TSV、XLSX、BibTeX、RIS、JSON 和 TXT")


def normalize(row, year):
    if not isinstance(row, dict):
        raise ValueError("每条论文记录应为对象")
    fields = {str(k).strip().lower(): v for k, v in row.items()}

    def get(*names):
        for name in names:
            v = fields.get(name)
            if isinstance(v, list):
                v = next(iter(v), None)
            if v is not None and str(v).strip():
                return str(v).strip()
        return ""

    title = get("title", "primary_title", "论文标题", "标题", "题名")
    link = public_url(get("html_url", "url", "urls", "链接", "详情页"))
    pdf = get("pdf_url", "pdf", "pdf链接", "pdf_url链接", "全文链接", "pdf地址")
    attachment = get("file_attachments1")
    if not pdf and attachment.lower().startswith(("http://", "https://")):
        pdf = attachment
    if not pdf and urlsplit(link).path.lower().endswith(".pdf"):
        pdf = link
    pdf = public_url(pdf)
    if not title and not pdf:
        raise ValueError("缺少标题或 PDF 直链")
    if not title:
        title = unquote(Path(urlsplit(pdf).path).name) or pdf
    doi = (
        re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", get("doi"))
        .strip()
        .lower()
    )
    if doi and not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        raise ValueError("DOI 格式不正确")
    y = get("year", "年份")
    if y and y != str(year):
        raise ValueError("论文年份与会议年份不一致")
    authors = fields.get("authors") or fields.get("author") or fields.get("作者") or []
    if not isinstance(authors, list):
        authors = re.split(r"\s+and\s+|[;；]", str(authors))
    session = get("session", "track", "分会场", "专题", "分组")
    explicit = get("paper_id", "id", "编号")
    identity = (
        "id:" + explicit
        if explicit
        else "doi:" + doi
        if doi
        else "url:" + pdf
        if not get("title", "primary_title", "论文标题", "标题", "题名")
        else "title:" + " ".join(title.casefold().split())
    )
    key = str(year) + "-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    return {
        "paper_id": key,
        "year": year,
        "title": title,
        "authors": [str(x).strip() for x in authors if str(x).strip()],
        "abstract": get("abstract", "摘要", "notes_abstract"),
        "doi": doi or None,
        "html_url": link or None,
        "pdf_url": pdf or None,
        "source": "list",
        "extra": {"session": session, "original_id": explicit},
    }


def parse(data, fmt, year):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("请选择 16 MB 以内的非空清单")
    items = {}
    duplicates = 0
    errors = []
    total = 0
    try:
        for total, row in enumerate(records(data, fmt.lower()), 1):
            if total > MAX_ROWS:
                raise ValueError("每次最多导入 5 万条记录")
            try:
                item = normalize(row, year)
                key = item["paper_id"]
                if key in items:
                    if items[key] != item:
                        raise ValueError(
                            "标识重复且内容冲突，请核对编号、DOI 或同名论文"
                        )
                    duplicates += 1
                else:
                    items[key] = item
            except ValueError as exc:
                if len(errors) < 10:
                    errors.append(f"第 {total} 条 · {exc}")
    except UnicodeDecodeError as exc:
        raise ValueError("请将文本另存为 UTF-8 编码后再上传") from exc
    except (ValueError, ImportError):
        raise
    except Exception as exc:
        raise ValueError("清单无法解析，请核对文件类型和内容") from exc
    if not total:
        raise ValueError("没有找到论文条目")
    return items, {
        "total": total,
        "valid": len(items),
        "duplicates": duplicates,
        "errors": errors,
        "invalid": total - len(items) - duplicates,
        "linked": sum(bool(x["pdf_url"]) for x in items.values()),
        "sample": list(items.values())[:10],
        "digest": hashlib.sha256(data).hexdigest(),
    }
