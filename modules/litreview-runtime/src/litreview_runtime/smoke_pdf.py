from __future__ import annotations

from pathlib import Path


def _pdf_escape(text: str) -> str:
    return text.replace('\\', r'\\').replace('(', r'\(').replace(')', r'\)').replace('\r', ' ').replace('\n', r'\n')


def write_tiny_pdf(path: Path, title: str = 'LitReview Runtime Smoke Paper') -> Path:
    """Write a tiny, valid-enough PDF with literal text streams.

    The file intentionally uses an uncompressed text stream so the packaged
    fallback parser can read it even when PyMuPDF/LiteParse are not installed.
    It is not meant for production PDF generation.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body_text = (
        f"{title}\\n"
        "Abstract: This smoke PDF verifies local scanning, PDF parsing, parse run JSON, and evidence chunks.\\n"
        "Introduction: The packaged executable should work without relying on the source tree.\\n"
        "Method: The simple parser can extract literal PDF text when PyMuPDF is missing.\\n"
        "Experiments: Searchable chunks are produced for agent evidence retrieval.\\n"
        "Conclusion: Packaged smoke test passed.\\n"
        "References: LitReview Runtime documentation."
    )
    # Draw each line separately for better extraction in PyMuPDF.
    y = 760
    lines = []
    for line in body_text.split('\\n'):
        lines.append(f"BT /F1 11 Tf 72 {y} Td ({_pdf_escape(line)}) Tj ET")
        y -= 24
    content = "\n".join(lines).encode('latin-1', errors='replace')

    objects: list[bytes] = []
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    objects.append(b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n")
    objects.append(b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n")
    objects.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    objects.append(b"5 0 obj\n<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream\nendobj\n")

    header = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    offsets: list[int] = []
    data = bytearray(header)
    for obj in objects:
        offsets.append(len(data))
        data.extend(obj)
    xref_offset = len(data)
    data.extend(f"xref\n0 {len(objects)+1}\n".encode())
    data.extend(b"0000000000 65535 f \n")
    for off in offsets:
        data.extend(f"{off:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode())
    path.write_bytes(bytes(data))
    return path
