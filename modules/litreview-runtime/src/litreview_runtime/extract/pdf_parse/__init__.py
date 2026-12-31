from __future__ import annotations

from .base import ParseOptions, ParseResult


def load_backend(name: str):
    normalized = (name or "liteparse").lower().strip()
    if normalized == "liteparse":
        from .liteparse_backend import LiteParseBackend
        return LiteParseBackend()
    if normalized == "markitdown":
        from .markitdown_backend import MarkItDownBackend
        return MarkItDownBackend()
    if normalized == "llamaparse":
        from .llamaparse_backend import LlamaParseBackend
        return LlamaParseBackend()
    if normalized == "simple":
        from .simple_backend import SimpleTextBackend
        return SimpleTextBackend()
    raise ValueError(f"unknown parse backend: {name}")


__all__ = ["ParseOptions", "ParseResult", "load_backend"]
