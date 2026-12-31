from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import ParsedPage, ParseOptions, ParseQuality, ParseResult
from .quality import assess_parse_quality


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _bbox_to_list(bbox: Any) -> list[float] | None:
    if bbox is None:
        return None
    if isinstance(bbox, dict):
        # Common variants: {x,y,width,height}, {x1,y1,x2,y2}, {left,top,right,bottom}
        keys = bbox.keys()
        if {"x", "y", "width", "height"}.issubset(keys):
            x = float(bbox["x"]); y = float(bbox["y"])
            return [x, y, x + float(bbox["width"]), y + float(bbox["height"])]
        if {"x1", "y1", "x2", "y2"}.issubset(keys):
            return [float(bbox["x1"]), float(bbox["y1"]), float(bbox["x2"]), float(bbox["y2"])]
        if {"left", "top", "right", "bottom"}.issubset(keys):
            return [float(bbox["left"]), float(bbox["top"]), float(bbox["right"]), float(bbox["bottom"])]
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        try:
            return [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])]
        except Exception:
            return None
    # Some bindings expose x/y/width/height attributes.
    if all(hasattr(bbox, k) for k in ["x", "y", "width", "height"]):
        x = float(getattr(bbox, "x")); y = float(getattr(bbox, "y"))
        return [x, y, x + float(getattr(bbox, "width")), y + float(getattr(bbox, "height"))]
    if all(hasattr(bbox, k) for k in ["x1", "y1", "x2", "y2"]):
        return [float(getattr(bbox, "x1")), float(getattr(bbox, "y1")), float(getattr(bbox, "x2")), float(getattr(bbox, "y2"))]
    return None


def _text_item_to_block(item: Any, page_no: int) -> dict[str, Any]:
    text = _get(item, "text", "content", "value", default="") or ""
    bbox = _bbox_to_list(_get(item, "bbox", "bounding_box", "bounds", "rect", default=None))
    block: dict[str, Any] = {"page_no": page_no, "text": str(text), "block_type": _get(item, "type", "kind", default="text") or "text"}
    if bbox is not None:
        block["bbox"] = bbox
    for key in ["x", "y", "width", "height", "font_size", "confidence"]:
        value = _get(item, key, default=None)
        if value is not None:
            block[key] = value
    if "bbox" not in block and all(k in block for k in ("x","y","width","height")):
        block["bbox"] = _bbox_to_list(block)
    return block


class LiteParseBackend:
    name = "liteparse"

    def _make_parser(self, options: ParseOptions):
        from liteparse import LiteParse  # type: ignore

        kwargs: dict[str, Any] = {
            "ocr_enabled": options.ocr_enabled,
            "ocr_language": options.ocr_language,
            "max_pages": options.max_pages,
            "target_pages": options.target_pages,
            "dpi": options.dpi,
            "preserve_very_small_text": options.preserve_very_small_text,
            "password": options.password,
            "quiet": options.quiet,
            "num_workers": options.num_workers,
        }
        if options.ocr_server_url:
            kwargs["ocr_server_url"] = options.ocr_server_url
        if options.tessdata_path:
            kwargs["tessdata_path"] = options.tessdata_path
        # Some versions may not accept None for optional fields. Drop them.
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        try:
            return LiteParse(**kwargs)
        except TypeError:
            # Compatibility with early Python bindings that only supported LiteParse().
            return LiteParse()

    def _extract_pages(self, parsed: Any) -> list[ParsedPage]:
        raw_pages = _get(parsed, "pages", default=None) or []
        pages: list[ParsedPage] = []
        for idx, page in enumerate(raw_pages, 1):
            page_no = int(_get(page, "page_num", "page_no", "page", "number", default=idx) or idx)
            text = _get(page, "text", default="") or ""
            markdown = _get(page, "markdown", default=None)
            raw_blocks = _get(page, "blocks") or _get(page, "text_items") or _get(page, "items") or []
            blocks: list[dict[str, Any]] = []
            for item in raw_blocks:
                try:
                    blocks.append(_text_item_to_block(item, page_no))
                except Exception:
                    continue
            screenshot_path = _get(page, "screenshot_path", "image_path", default=None)
            pages.append(ParsedPage(page_no=page_no, text=str(text), markdown=markdown, screenshot_path=screenshot_path, blocks=blocks))
        return pages

    def _save_screenshots(self, parser: Any, path: Path, pages: list[ParsedPage], options: ParseOptions) -> list[dict[str, Any]]:
        if not options.save_screenshots or not options.output_dir:
            return []
        out = options.output_dir / "screenshots"
        out.mkdir(parents=True, exist_ok=True)
        page_numbers = [p.page_no for p in pages] or None
        try:
            shots = parser.screenshot(str(path), page_numbers=page_numbers)
        except Exception as exc:
            return [{"type": "screenshot_error", "error": str(exc)}]
        artifacts: list[dict[str, Any]] = []
        for shot in shots or []:
            page_no = int(_get(shot, "page_num", "page_no", "page", default=0) or 0)
            image_bytes = _get(shot, "image_bytes", "bytes", "data", default=None)
            if image_bytes is None:
                continue
            png_path = out / f"page_{page_no or len(artifacts) + 1:04d}.png"
            png_path.write_bytes(bytes(image_bytes))
            width = _get(shot, "width", default=None)
            height = _get(shot, "height", default=None)
            artifacts.append({"type": "page_screenshot", "page_no": page_no, "path": str(png_path), "width": width, "height": height})
            for page in pages:
                if page.page_no == page_no:
                    page.screenshot_path = str(png_path)
                    break
        return artifacts

    def parse(self, path: Path, options: ParseOptions) -> ParseResult:
        try:
            parser = self._make_parser(options)
        except Exception as exc:
            return ParseResult(
                backend=self.name,
                status="failed",
                markdown=None,
                plain_text=None,
                pages=[],
                quality=ParseQuality(0.0, False, ["liteparse missing or failed to initialize"]),
                error_msg=f"liteparse is not installed or failed to initialize: {exc}",
            )
        try:
            parsed = parser.parse(str(path))
            pages = self._extract_pages(parsed)
            plain_text = _get(parsed, "text", default=None) or "\n\n".join(p.text for p in pages)
            markdown = _get(parsed, "markdown", default=None)
            artifacts = self._save_screenshots(parser, path, pages, options)
            result = ParseResult(self.name, "success", markdown, str(plain_text or ""), pages, ParseQuality(0.0, False), artifacts=artifacts)
            result.quality = assess_parse_quality(result)
            return result
        except Exception as exc:
            return ParseResult(self.name, "failed", None, None, [], ParseQuality(0.0, False), error_msg=str(exc))
