from __future__ import annotations
import os
import hashlib
import re
from uuid import uuid4
from typing import Any, Dict, List
import pyarrow as pa
import pyarrow.parquet as pq

class ParquetWriter:
    def __init__(self, root_dir: str, batch_size: int = 500):
        self.root_dir = root_dir
        self.run_id = uuid4().hex
        self.batch_size = batch_size
        self.buf: List[Dict[str, Any]] = []
        self.part_counter: dict[tuple[str,int], int] = {}

    def add(self, rec: Dict[str, Any]):
        self.buf.append({**rec, "extra": rec.get("extra") or None})
        if len(self.buf) >= self.batch_size:
            self.flush()

    def flush(self):
        if not self.buf:
            return
        groups: dict[tuple[str,int], List[Dict[str, Any]]] = {}
        for r in self.buf:
            key = (r.get("venue","UNKNOWN"), int(r.get("year") or 0))
            groups.setdefault(key, []).append(r)

        for (venue, year), rows in groups.items():
            out_dir = os.path.join(self.root_dir, "dataset", "papers", f"venue={venue}", f"year={year}")
            os.makedirs(out_dir, exist_ok=True)
            part = self.part_counter.get((venue,year), 0)
            self.part_counter[(venue,year)] = part + 1
            out_path = os.path.join(out_dir, f"part-{self.run_id}-{part:04d}.parquet")
            table = pa.Table.from_pylist(rows)
            pq.write_table(table, out_path + ".tmp", compression="zstd")
            os.replace(out_path + ".tmp", out_path)
        self.buf.clear()

    def close(self):
        self.flush()

def pdf_path(root_dir: str, venue: str, year: int, paper_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,140}",paper_id):
        paper_id = hashlib.sha256(paper_id.encode()).hexdigest()
    return os.path.join(root_dir, "pdf", f"venue={venue}", f"year={year}", f"{paper_id}.pdf")
