from __future__ import annotations

from pathlib import Path

from .base import ParsedPage, ParseOptions, ParseQuality, ParseResult
from .quality import assess_parse_quality


class MarkItDownBackend:
    name = "markitdown"

    def parse(self, path: Path, options: ParseOptions) -> ParseResult:
        try:
            from markitdown import MarkItDown  # type: ignore
        except Exception as exc:
            return ParseResult(self.name, "failed", None, None, [], ParseQuality(0.0, False, ["markitdown missing"]), error_msg=str(exc))
        try:
            md = MarkItDown()
            converted = md.convert(str(path))
            text = getattr(converted, "text_content", None) or str(converted)
            result = ParseResult(
                self.name,
                "success",
                text,
                text,
                [ParsedPage(page_no=1, text=text, markdown=text)],
                ParseQuality(0.0, False),
            )
            result.quality = assess_parse_quality(result)
            return result
        except Exception as exc:
            return ParseResult(self.name, "failed", None, None, [], ParseQuality(0.0, False), error_msg=str(exc))
