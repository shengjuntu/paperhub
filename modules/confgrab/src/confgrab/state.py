from __future__ import annotations
import sqlite3
from typing import Optional

SCHEMA = '''
CREATE TABLE IF NOT EXISTS papers (
  paper_id TEXT PRIMARY KEY,
  venue TEXT,
  year INTEGER,
  html_url TEXT,
  pdf_url TEXT,
  status TEXT,
  last_error TEXT,
  pdf_path TEXT,
  pdf_sha256 TEXT,
  pdf_bytes INTEGER,
  updated_ts TEXT
);
CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status);
CREATE INDEX IF NOT EXISTS idx_papers_venue_year ON papers(venue, year);
'''

class StateDB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    def get_status(self, paper_id: str) -> Optional[str]:
        cur = self.conn.execute("SELECT status FROM papers WHERE paper_id=?", (paper_id,))
        row = cur.fetchone()
        return row[0] if row else None

    def get_file(self, paper_id, venue, year):
        return self.conn.execute(
            "SELECT pdf_path,pdf_sha256,pdf_bytes,pdf_url FROM papers WHERE paper_id=? AND venue=? AND year=?",
            (paper_id,venue,year)).fetchone()

    def upsert(self, *, paper_id: str, venue: str, year: int, html_url: str|None, pdf_url: str|None,
               status: str, last_error: str|None, pdf_path: str|None, pdf_sha256: str|None, pdf_bytes: int|None,
               updated_ts: str):
        self.conn.execute(
            '''
            INSERT INTO papers(paper_id, venue, year, html_url, pdf_url, status, last_error, pdf_path, pdf_sha256, pdf_bytes, updated_ts)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(paper_id) DO UPDATE SET
              venue=excluded.venue,
              year=excluded.year,
              html_url=excluded.html_url,
              pdf_url=excluded.pdf_url,
              status=excluded.status,
              last_error=excluded.last_error,
              pdf_path=excluded.pdf_path,
              pdf_sha256=excluded.pdf_sha256,
              pdf_bytes=excluded.pdf_bytes,
              updated_ts=excluded.updated_ts
            ''',
            (paper_id, venue, year, html_url, pdf_url, status, last_error, pdf_path, pdf_sha256, pdf_bytes, updated_ts),
        )
        self.conn.commit()
