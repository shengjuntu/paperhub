from __future__ import annotations

from pathlib import Path

from .base import ParseOptions, ParseQuality, ParseResult


class LlamaParseBackend:
    name = "llamaparse"

    def parse(self, path: Path, options: ParseOptions) -> ParseResult:
        if not options.allow_cloud:
            return ParseResult(self.name, "failed", None, None, [], ParseQuality(0.0, False, ["cloud parser disabled"]), error_msg="LlamaParse requires allow_cloud=true")
        try:
            from llama_cloud_services import LlamaParse  # type: ignore
        except Exception as exc:
            return ParseResult(self.name, "failed", None, None, [], ParseQuality(0.0, False, ["llamaparse missing"]), error_msg=str(exc))
        try:
            parser = LlamaParse(result_type="markdown")
            docs = parser.load_data(str(path))
            text = "\n\n".join(getattr(d, "text", "") for d in docs)
            from .base import ParsedPage
            from .quality import assess_parse_quality
            result = ParseResult(self.name, "success", text, text, [ParsedPage(1, text, text)], ParseQuality(0.0, False))
            result.quality = assess_parse_quality(result)
            return result
        except Exception as exc:
            return ParseResult(self.name, "failed", None, None, [], ParseQuality(0.0, False), error_msg=str(exc))
