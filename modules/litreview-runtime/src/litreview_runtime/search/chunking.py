from __future__ import annotations


def chunk_text(text: str, *, max_words: int = 260, overlap_words: int = 40) -> list[dict[str, object]]:
    words = text.split()
    if not words:
        return []
    chunks: list[dict[str, object]] = []
    step = max(1, max_words - overlap_words)
    for idx, start in enumerate(range(0, len(words), step), 1):
        part = words[start : start + max_words]
        if not part:
            break
        chunks.append({
            "text": " ".join(part),
            "section_path": f"chunk-{idx}",
            "token_count": len(part),
        })
        if start + max_words >= len(words):
            break
    return chunks
