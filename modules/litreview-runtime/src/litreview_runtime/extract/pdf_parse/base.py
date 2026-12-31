from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(slots=True)
class ParseOptions:
    """Common parse options understood by local and premium backends.

    Backends should ignore options they do not support. Keep this object small and
    serializable so CLI/Web/Agent callers can pass it through without backend-specific
    coupling.
    """

    save_screenshots: bool = False
    ocr_enabled: bool = True
    ocr_language: str = "eng"
    ocr_server_url: str | None = None
    tessdata_path: str | None = None
    max_pages: int | None = None
    target_pages: str | None = None
    dpi: int = 150
    preserve_very_small_text: bool = False
    password: str | None = None
    quiet: bool = True
    num_workers: int = 4
    output_dir: Path | None = None
    allow_cloud: bool = False


@dataclass(slots=True)
class ParsedPage:
    page_no: int
    text: str
    markdown: str | None = None
    screenshot_path: str | None = None
    blocks: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class ParseQuality:
    score: float
    ok: bool
    reasons: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParseResult:
    backend: str
    status: str
    markdown: str | None
    plain_text: str | None
    pages: list[ParsedPage]
    quality: ParseQuality
    error_msg: str | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)


class PdfParseBackend(Protocol):
    name: str

    def parse(self, path: Path, options: ParseOptions) -> ParseResult:
        ...
