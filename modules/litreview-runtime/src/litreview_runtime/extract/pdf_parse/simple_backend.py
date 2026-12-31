from __future__ import annotations

import re
from pathlib import Path

from .base import ParsedPage, ParseOptions, ParseQuality, ParseResult
from .quality import assess_parse_quality

_LITERAL_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")


def _decode_pdf_literal(raw: bytes) -> str:
    # raw includes surrounding parentheses. This intentionally handles the common
    # escaped characters needed by our smoke PDF and many simple text streams.
    inner = raw[1:-1]
    out = bytearray()
    i = 0
    while i < len(inner):
        b = inner[i]
        if b == 0x5C and i + 1 < len(inner):  # backslash
            i += 1
            esc = inner[i]
            if esc == ord('n'):
                out.append(0x0A)
            elif esc == ord('r'):
                out.append(0x0D)
            elif esc == ord('t'):
                out.append(0x09)
            elif esc in (ord('('), ord(')'), ord('\\')):
                out.append(esc)
            elif 48 <= esc <= 55:
                octal = bytes([esc])
                for _ in range(2):
                    if i + 1 < len(inner) and 48 <= inner[i + 1] <= 55:
                        i += 1
                        octal += bytes([inner[i]])
                    else:
                        break
                try:
                    out.append(int(octal, 8) & 0xFF)
                except Exception:
                    pass
            else:
                out.append(esc)
        else:
            out.append(b)
        i += 1
    return out.decode('utf-8', errors='ignore') or out.decode('latin-1', errors='ignore')


def _extract_literal_pdf_text(path: Path, max_chars: int = 2_000_000) -> str:
    data = path.read_bytes()[:max_chars]
    pieces: list[str] = []
    for m in _LITERAL_RE.finditer(data):
        text = _decode_pdf_literal(m.group(0)).strip()
        # Skip common metadata-like one-letter fragments; keep real words.
        if len(text) >= 3 and any(ch.isalpha() for ch in text):
            pieces.append(text)
    # De-duplicate adjacent repeats caused by resource dictionaries.
    compact: list[str] = []
    for text in pieces:
        if not compact or compact[-1] != text:
            compact.append(text)
    return "\n".join(compact)


def selected_pages(target, total, maximum):
    if not target:
        return range(1,min(total,maximum or total)+1)
    selected=set()
    for part in target.split(","):
        match=re.fullmatch(r"(\d+)(?:-(\d+))?",part.strip())
        if not match:
            raise ValueError("页码使用 1,3-5 格式")
        start=int(match[1]);end=int(match[2] or start)
        if not 1<=start<=end<=total:
            raise ValueError(f"页码超出范围，原文共 {total} 页")
        selected.update(range(start,end+1))
    ordered=sorted(selected)
    return ordered[:maximum] if maximum else ordered


class SimpleTextBackend:
    """Zero-heavy-dependency fallback.

    It reads .txt/.md directly, attempts PyMuPDF for PDFs if present, and finally
    falls back to literal text extraction from uncompressed PDF streams. The last
    mode is deliberately small: it keeps packaged smoke tests and locked-down
    customer machines diagnosable, not a replacement for LiteParse.
    """

    name = "simple"

    def _result_from_text(self, text: str, *, markdown: str | None = None, artifact: dict | None = None) -> ParseResult:
        result = ParseResult(
            backend=self.name,
            status="success",
            markdown=markdown,
            plain_text=text,
            pages=[ParsedPage(page_no=1, text=text, markdown=markdown)],
            quality=ParseQuality(0.0, False),
            artifacts=[artifact] if artifact else [],
        )
        result.quality = assess_parse_quality(result)
        return result

    def parse(self, path: Path, options: ParseOptions) -> ParseResult:
        suffix = path.suffix.lower()
        try:
            if suffix in {".txt", ".md"}:
                text = path.read_text(encoding="utf-8", errors="ignore")
                return self._result_from_text(text, markdown=text if suffix == ".md" else None)
            if suffix == ".pdf":
                try:
                    import fitz  # type: ignore
                    pages: list[ParsedPage] = []
                    with fitz.open(str(path)) as doc:  # type: ignore[attr-defined]
                        for i in selected_pages(options.target_pages,len(doc),options.max_pages):
                            pages.append(ParsedPage(page_no=i, text=doc.load_page(i-1).get_text("text") or ""))
                    text = "\n\n".join(p.text for p in pages)
                    result = ParseResult(self.name, "success", None, text, pages, ParseQuality(0.0, False), artifacts=[{"type": "parser", "name": "pymupdf"}])
                    result.quality = assess_parse_quality(result)
                    return result
                except Exception as fitz_exc:
                    if options.target_pages:
                        raise ValueError(f"指定页解析失败：{fitz_exc}") from fitz_exc
                    literal = _extract_literal_pdf_text(path)
                    if literal.strip():
                        return self._result_from_text(
                            literal,
                            artifact={
                                "type": "parser",
                                "name": "literal_pdf_fallback",
                                "note": "Used only because PyMuPDF/LiteParse was unavailable or failed.",
                                "pymupdf_error": str(fitz_exc),
                            },
                        )
                    return ParseResult(
                        backend=self.name,
                        status="failed",
                        markdown=None,
                        plain_text=None,
                        pages=[],
                        quality=ParseQuality(0.0, False, ["PyMuPDF missing and literal PDF fallback found no text"]),
                        error_msg=f"Simple backend cannot parse {suffix}; install liteparse or PyMuPDF. Detail: {fitz_exc}",
                    )
            return ParseResult(
                backend=self.name,
                status="failed",
                markdown=None,
                plain_text=None,
                pages=[],
                quality=ParseQuality(0.0, False, ["unsupported file type"]),
                error_msg=f"Simple backend cannot parse {suffix}; use LiteParse or MarkItDown.",
            )
        except Exception as exc:  # pragma: no cover - defensive packaging fallback
            return ParseResult(self.name, "failed", None, None, [], ParseQuality(0.0, False), error_msg=str(exc))
