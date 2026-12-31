from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .models import LLMTriageResult, Paper, ScoreResult


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LitReviewDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def disk_path(self,original,relative):
        if not relative:
            return original
        from pathlib import PurePosixPath
        import re
        if not re.fullmatch(r"raw/pdf/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{64}\.pdf",relative):
            raise ValueError("无效的托管路径")
        return str(self.path.resolve().parent.joinpath(*PurePosixPath(relative).parts))

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path,timeout=30)
        con.create_function("disk_path",2,self.disk_path)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
            yield con
            con.commit()
        finally:
            con.close()

    def init(self) -> None:
        with self.connect() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS papers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    version TEXT,
                    title TEXT NOT NULL,
                    abstract TEXT,
                    authors_json TEXT NOT NULL,
                    primary_category TEXT,
                    categories_json TEXT NOT NULL,
                    published_at TEXT,
                    updated_at TEXT,
                    pdf_url TEXT,
                    html_url TEXT,
                    comment TEXT,
                    journal_ref TEXT,
                    doi TEXT,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    raw_json TEXT,
                    UNIQUE(source, source_id)
                );

                CREATE INDEX IF NOT EXISTS idx_papers_published_at ON papers(published_at);
                CREATE INDEX IF NOT EXISTS idx_papers_last_seen_at ON papers(last_seen_at);
                CREATE INDEX IF NOT EXISTS idx_papers_primary_category ON papers(primary_category);
                CREATE INDEX IF NOT EXISTS idx_papers_source_id ON papers(source_id);

                CREATE TABLE IF NOT EXISTS ingest_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    query TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    inserted_count INTEGER DEFAULT 0,
                    updated_count INTEGER DEFAULT 0,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS paper_scores (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    profile_name TEXT NOT NULL,
                    score REAL NOT NULL,
                    priority TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    reason TEXT,
                    matched_positive_json TEXT NOT NULL,
                    matched_negative_json TEXT NOT NULL,
                    scored_at TEXT NOT NULL,
                    UNIQUE(paper_id, profile_name)
                );

                CREATE INDEX IF NOT EXISTS idx_paper_scores_profile_priority
                    ON paper_scores(profile_name, priority, score DESC);

                CREATE TABLE IF NOT EXISTS paper_marks (
                    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    label TEXT NOT NULL,
                    note TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(paper_id, label)
                );

                CREATE INDEX IF NOT EXISTS idx_paper_marks_label ON paper_marks(label);

                CREATE TABLE IF NOT EXISTS llm_triage_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_name TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    total_count INTEGER DEFAULT 0,
                    success_count INTEGER DEFAULT 0,
                    failed_count INTEGER DEFAULT 0,
                    skipped_count INTEGER DEFAULT 0,
                    cache_hit_count INTEGER DEFAULT 0,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS llm_triage_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    profile_name TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    relevance_score REAL NOT NULL,
                    novelty_score REAL NOT NULL,
                    practical_value_score REAL NOT NULL,
                    composite_score REAL NOT NULL,
                    priority TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    one_line_summary TEXT,
                    reason TEXT,
                    concerns_json TEXT NOT NULL,
                    suggested_action TEXT,
                    raw_json TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(paper_id, profile_name, provider, model)
                );

                CREATE INDEX IF NOT EXISTS idx_llm_triage_profile_priority
                    ON llm_triage_results(profile_name, priority, composite_score DESC);
                CREATE INDEX IF NOT EXISTS idx_llm_triage_action
                    ON llm_triage_results(profile_name, suggested_action);

                CREATE TABLE IF NOT EXISTS llm_triage_failures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    profile_name TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    error TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_llm_triage_failures_profile
                    ON llm_triage_failures(profile_name, created_at DESC);

                CREATE TABLE IF NOT EXISTS core_papers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    aliases_json TEXT NOT NULL,
                    topic TEXT,
                    importance REAL NOT NULL DEFAULT 0.5,
                    source TEXT,
                    source_id TEXT,
                    doi TEXT,
                    semantic_scholar_id TEXT,
                    openalex_id TEXT,
                    notes TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(title, topic)
                );

                CREATE INDEX IF NOT EXISTS idx_core_papers_topic
                    ON core_papers(topic, importance DESC);
                CREATE INDEX IF NOT EXISTS idx_core_papers_source
                    ON core_papers(source, source_id);
                """
            )
            # Lightweight migrations for databases created by v0.2.0.
            self._ensure_column(con, "llm_triage_runs", "skipped_count", "INTEGER DEFAULT 0")
            self._ensure_column(con, "llm_triage_runs", "cache_hit_count", "INTEGER DEFAULT 0")
            self._init_v030(con)
            self._ensure_column(con,"paper_files","managed_rel","TEXT")
            con.execute("CREATE INDEX IF NOT EXISTS idx_managed_pdf ON paper_files(managed_rel)")
            self._ensure_column(con, "paper_parse_runs", "diagnostics_json", "TEXT")

    def _init_v030(self, con: sqlite3.Connection) -> None:
        """Schema extensions for v0.3: local files, parse runs, chunks, jobs, and Agent tool audit."""
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS paper_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
                path TEXT NOT NULL UNIQUE,
                sha256 TEXT,
                size_bytes INTEGER,
                file_type TEXT,
                ctime TEXT,
                mtime TEXT,
                discovered_at TEXT NOT NULL,
                parse_status TEXT DEFAULT 'pending',
                error_msg TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_paper_files_paper ON paper_files(paper_id);
            CREATE INDEX IF NOT EXISTS idx_paper_files_sha ON paper_files(sha256);

            CREATE TABLE IF NOT EXISTS paper_parse_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
                file_id INTEGER NOT NULL REFERENCES paper_files(id) ON DELETE CASCADE,
                backend TEXT NOT NULL,
                status TEXT NOT NULL,
                quality_score REAL,
                page_count INTEGER DEFAULT 0,
                text_chars INTEGER DEFAULT 0,
                markdown_path TEXT,
                text_path TEXT,
                json_path TEXT,
                diagnostics_json TEXT,
                error_msg TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_parse_runs_file ON paper_parse_runs(file_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS paper_pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parse_run_id INTEGER NOT NULL REFERENCES paper_parse_runs(id) ON DELETE CASCADE,
                paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
                file_id INTEGER NOT NULL REFERENCES paper_files(id) ON DELETE CASCADE,
                page_no INTEGER NOT NULL,
                text TEXT,
                markdown TEXT,
                screenshot_path TEXT,
                blocks_json TEXT,
                UNIQUE(parse_run_id, page_no)
            );

            CREATE TABLE IF NOT EXISTS paper_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id INTEGER REFERENCES papers(id) ON DELETE CASCADE,
                file_id INTEGER REFERENCES paper_files(id) ON DELETE CASCADE,
                parse_run_id INTEGER REFERENCES paper_parse_runs(id) ON DELETE CASCADE,
                page_start INTEGER,
                page_end INTEGER,
                section_path TEXT,
                text TEXT NOT NULL,
                token_count INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_paper_chunks_paper ON paper_chunks(paper_id);
            CREATE INDEX IF NOT EXISTS idx_paper_chunks_file ON paper_chunks(file_id);

            CREATE VIRTUAL TABLE IF NOT EXISTS paper_chunks_fts USING fts5(
                text,
                content='paper_chunks',
                content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS paper_chunks_ai AFTER INSERT ON paper_chunks BEGIN
                INSERT INTO paper_chunks_fts(rowid, text) VALUES (new.id, new.text);
            END;
            CREATE TRIGGER IF NOT EXISTS paper_chunks_ad AFTER DELETE ON paper_chunks BEGIN
                INSERT INTO paper_chunks_fts(paper_chunks_fts, rowid, text) VALUES('delete', old.id, old.text);
            END;
            CREATE TRIGGER IF NOT EXISTS paper_chunks_au AFTER UPDATE ON paper_chunks BEGIN
                INSERT INTO paper_chunks_fts(paper_chunks_fts, rowid, text) VALUES('delete', old.id, old.text);
                INSERT INTO paper_chunks_fts(rowid, text) VALUES (new.id, new.text);
            END;

            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                progress REAL DEFAULT 0,
                input_json TEXT,
                result_json TEXT,
                error_msg TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at DESC);

            CREATE TABLE IF NOT EXISTS agent_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id TEXT NOT NULL UNIQUE,
                token_hash TEXT NOT NULL UNIQUE,
                scopes_json TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS agent_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id TEXT,
                tool_name TEXT NOT NULL,
                request_json TEXT,
                response_json TEXT,
                status TEXT NOT NULL,
                error_msg TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_events_agent ON agent_events(agent_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS paper_reading_cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                profile_name TEXT NOT NULL DEFAULT 'default',
                status TEXT NOT NULL DEFAULT 'draft',
                source TEXT NOT NULL DEFAULT 'template',
                template_version TEXT NOT NULL DEFAULT 'reading-card-v1',
                summary TEXT,
                sections_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(paper_id, profile_name)
            );
            CREATE INDEX IF NOT EXISTS idx_reading_cards_profile ON paper_reading_cards(profile_name, updated_at DESC);
            """
        )

    def _ensure_column(self, con: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        cols = [r["name"] for r in con.execute(f"PRAGMA table_info({table})").fetchall()]
        if column not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def begin_ingest_run(self, source: str, query: str) -> int:
        with self.connect() as con:
            cur = con.execute(
                "INSERT INTO ingest_runs(source, query, started_at, status) VALUES (?, ?, ?, ?)",
                (source, query, utc_now(), "running"),
            )
            return int(cur.lastrowid)

    def finish_ingest_run(
        self,
        run_id: int,
        status: str,
        inserted_count: int = 0,
        updated_count: int = 0,
        error: str | None = None,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """
                UPDATE ingest_runs
                SET finished_at=?, status=?, inserted_count=?, updated_count=?, error=?
                WHERE id=?
                """,
                (utc_now(), status, inserted_count, updated_count, error, run_id),
            )

    def list_ingest_runs(self, limit: int = 50) -> list[sqlite3.Row]:
        with self.connect() as con:
            return list(con.execute("SELECT * FROM ingest_runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall())

    def upsert_paper(self, paper: Paper) -> tuple[int, bool]:
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            return self.write_paper(con, paper)

    def write_paper(self, con: sqlite3.Connection, paper: Paper, *, local_hint: bool = False) -> tuple[int, bool]:
        """Write inside the caller's transaction. Filename guesses may only create a record."""
        now = utc_now()
        existing = con.execute(
            "SELECT id FROM papers WHERE source=? AND source_id=?",
            (paper.source, paper.source_id),
        ).fetchone()
        if existing and local_hint:
            return int(existing["id"]), False
        values = (
            paper.source,
            paper.source_id,
            paper.version,
            paper.title,
            paper.abstract,
            json.dumps(paper.authors, ensure_ascii=False),
            paper.primary_category,
            json.dumps(paper.categories, ensure_ascii=False),
            paper.published_at,
            paper.updated_at,
            paper.pdf_url,
            paper.html_url,
            paper.comment,
            paper.journal_ref,
            paper.doi,
            now,
            json.dumps(paper.raw, ensure_ascii=False),
        )
        if existing:
            con.execute(
                """
                UPDATE papers
                SET version=?, title=?, abstract=?, authors_json=?, primary_category=?, categories_json=?,
                    published_at=?, updated_at=?, pdf_url=?, html_url=?, comment=?, journal_ref=?, doi=?,
                    last_seen_at=?, raw_json=?
                WHERE id=?
                """,
                values[2:] + (int(existing["id"]),),
            )
            return int(existing["id"]), False
        cur = con.execute(
            """
            INSERT INTO papers(
                source, source_id, version, title, abstract, authors_json, primary_category,
                categories_json, published_at, updated_at, pdf_url, html_url, comment, journal_ref,
                doi, created_at, last_seen_at, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values[:15] + (now, values[15], values[16]),
        )
        return int(cur.lastrowid), True

    def get_paper_by_source_id(self, source_id: str, source: str = "arxiv") -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute(
                "SELECT * FROM papers WHERE source=? AND source_id=?",
                (source, source_id),
            ).fetchone()

    def list_papers(
        self,
        since: str | None = None,
        source: str | None = None,
        category: str | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if since:
            clauses.append("published_at >= ?")
            params.append(since)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if category:
            clauses.append("(primary_category = ? OR categories_json LIKE ?)")
            params.extend([category, f'%"{category}"%'])
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"""
            SELECT p.*, (SELECT group_concat(label, ',') FROM paper_marks m WHERE m.paper_id = p.id) AS marks_csv
            FROM papers p {where}
            ORDER BY published_at DESC, updated_at DESC LIMIT ?
        """
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def list_scored_papers(
        self,
        profile_name: str,
        priority: str | None = None,
        since: str | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        clauses = ["s.profile_name = ?"]
        params: list[Any] = [profile_name]
        if priority:
            clauses.append("s.priority = ?")
            params.append(priority)
        if since:
            clauses.append("p.published_at >= ?")
            params.append(since)
        where = " AND ".join(clauses)
        sql = f"""
            SELECT p.*, s.score, s.priority, s.tags_json, s.reason,
                   s.matched_positive_json, s.matched_negative_json, s.scored_at,
                   (SELECT group_concat(label, ',') FROM paper_marks m WHERE m.paper_id = p.id) AS marks_csv
            FROM papers p
            JOIN paper_scores s ON s.paper_id = p.id
            WHERE {where}
            ORDER BY s.score DESC, p.published_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def unscored_or_all_papers(
        self,
        profile_name: str,
        rescore: bool = False,
        limit: int = 1000,
        since: str | None = None,
        skip_labels: list[str] | None = None,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if since:
            clauses.append("p.published_at >= ?")
            params.append(since)
        if skip_labels:
            placeholders = ",".join("?" for _ in skip_labels)
            clauses.append(f"NOT EXISTS (SELECT 1 FROM paper_marks m WHERE m.paper_id = p.id AND m.label IN ({placeholders}))")
            params.extend(skip_labels)
        if rescore:
            where = "WHERE " + " AND ".join(clauses) if clauses else ""
            sql = f"SELECT p.* FROM papers p {where} ORDER BY p.published_at DESC LIMIT ?"
            params.append(limit)
        else:
            clauses.append("s.id IS NULL")
            where = " AND ".join(clauses)
            sql = f"""
                SELECT p.* FROM papers p
                LEFT JOIN paper_scores s ON s.paper_id = p.id AND s.profile_name = ?
                WHERE {where}
                ORDER BY p.published_at DESC
                LIMIT ?
            """
            params = [profile_name] + params + [limit]
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def untriaged_or_all_papers(
        self,
        profile_name: str,
        provider: str,
        model: str,
        rescore: bool = False,
        limit: int = 100,
        since: str | None = None,
        skip_labels: list[str] | None = None,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if since:
            clauses.append("p.published_at >= ?")
            params.append(since)
        if skip_labels:
            placeholders = ",".join("?" for _ in skip_labels)
            clauses.append(f"NOT EXISTS (SELECT 1 FROM paper_marks m WHERE m.paper_id = p.id AND m.label IN ({placeholders}))")
            params.extend(skip_labels)
        if rescore:
            where = "WHERE " + " AND ".join(clauses) if clauses else ""
            sql = f"SELECT p.* FROM papers p {where} ORDER BY p.published_at DESC LIMIT ?"
            params.append(limit)
        else:
            clauses.append("t.id IS NULL")
            where = " AND ".join(clauses)
            sql = f"""
                SELECT p.* FROM papers p
                LEFT JOIN llm_triage_results t
                  ON t.paper_id = p.id
                 AND t.profile_name = ?
                 AND t.provider = ?
                 AND t.model = ?
                WHERE {where}
                ORDER BY p.published_at DESC
                LIMIT ?
            """
            params = [profile_name, provider, model] + params + [limit]
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def save_score(self, paper_id: int, profile_name: str, result: ScoreResult) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO paper_scores(
                    paper_id, profile_name, score, priority, tags_json, reason,
                    matched_positive_json, matched_negative_json, scored_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id, profile_name) DO UPDATE SET
                    score=excluded.score,
                    priority=excluded.priority,
                    tags_json=excluded.tags_json,
                    reason=excluded.reason,
                    matched_positive_json=excluded.matched_positive_json,
                    matched_negative_json=excluded.matched_negative_json,
                    scored_at=excluded.scored_at
                """,
                (
                    paper_id,
                    profile_name,
                    result.score,
                    result.priority,
                    json.dumps(result.tags, ensure_ascii=False),
                    result.reason,
                    json.dumps(result.matched_positive, ensure_ascii=False),
                    json.dumps(result.matched_negative, ensure_ascii=False),
                    utc_now(),
                ),
            )


    def get_score(self, paper_id: int, profile_name: str = "default") -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute(
                """
                SELECT * FROM paper_scores
                WHERE paper_id=? AND profile_name=?
                """,
                (paper_id, profile_name),
            ).fetchone()

    def get_latest_triage_result(
        self,
        paper_id: int,
        profile_name: str = "default",
        provider: str | None = None,
        model: str | None = None,
    ) -> sqlite3.Row | None:
        clauses = ["paper_id=?", "profile_name=?"]
        params: list[Any] = [paper_id, profile_name]
        if provider:
            clauses.append("provider=?")
            params.append(provider)
        if model:
            clauses.append("model=?")
            params.append(model)
        where = " AND ".join(clauses)
        with self.connect() as con:
            return con.execute(
                f"""
                SELECT * FROM llm_triage_results
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT 1
                """,
                params,
            ).fetchone()

    def scoring_overview(self, profile_name: str = "default") -> dict[str, int]:
        with self.connect() as con:
            row = con.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM papers) AS total_papers,
                  (SELECT COUNT(*) FROM paper_scores WHERE profile_name=?) AS scored_papers,
                  (SELECT COUNT(*) FROM paper_scores WHERE profile_name=? AND priority='high') AS high_priority,
                  (SELECT COUNT(*) FROM paper_scores WHERE profile_name=? AND priority='medium') AS medium_priority,
                  (SELECT COUNT(*) FROM paper_scores WHERE profile_name=? AND priority='low') AS low_priority,
                  (SELECT COUNT(*) FROM papers p WHERE NOT EXISTS (
                      SELECT 1 FROM paper_scores s WHERE s.paper_id=p.id AND s.profile_name=?
                  )) AS unscored_papers,
                  (SELECT COUNT(*) FROM llm_triage_results WHERE profile_name=?) AS triaged_papers,
                  (SELECT COUNT(*) FROM llm_triage_results WHERE profile_name=? AND suggested_action='deep_read') AS triage_deep_read,
                  (SELECT COUNT(*) FROM llm_triage_results WHERE profile_name=? AND suggested_action='read_later') AS triage_read_later,
                  (SELECT COUNT(*) FROM llm_triage_results WHERE profile_name=? AND suggested_action='skim') AS triage_skim,
                  (SELECT COUNT(*) FROM llm_triage_results WHERE profile_name=? AND suggested_action='ignore') AS triage_ignore
                """,
                (profile_name, profile_name, profile_name, profile_name, profile_name, profile_name, profile_name, profile_name, profile_name, profile_name),
            ).fetchone()
            return {k: int(row[k] or 0) for k in row.keys()}

    def list_triage_runs(self, limit: int = 50, profile_name: str | None = None) -> list[sqlite3.Row]:
        params: list[Any] = []
        where = ""
        if profile_name:
            where = "WHERE profile_name=?"
            params.append(profile_name)
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(f"""
                SELECT * FROM llm_triage_runs
                {where}
                ORDER BY started_at DESC, id DESC
                LIMIT ?
            """, params).fetchall())

    def mark_paper(self, source_id: str, label: str, note: str | None = None, source: str = "arxiv") -> None:
        paper = self.get_paper_by_source_id(source_id, source=source)
        if not paper:
            raise KeyError(f"paper not found: {source}:{source_id}")
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO paper_marks(paper_id, label, note, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(paper_id, label) DO UPDATE SET note=excluded.note, created_at=excluded.created_at
                """,
                (int(paper["id"]), label, note, utc_now()),
            )

    def unmark_paper(self, source_id: str, label: str, source: str = "arxiv") -> int:
        paper = self.get_paper_by_source_id(source_id, source=source)
        if not paper:
            raise KeyError(f"paper not found: {source}:{source_id}")
        with self.connect() as con:
            cur = con.execute("DELETE FROM paper_marks WHERE paper_id=? AND label=?", (int(paper["id"]), label))
            return int(cur.rowcount)

    def list_marks(self, label: str | None = None, since: str | None = None, limit: int = 100) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if label:
            clauses.append("m.label = ?")
            params.append(label)
        if since:
            clauses.append("m.created_at >= ?")
            params.append(since)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"""
            SELECT p.*, m.label AS mark_label, m.note AS mark_note, m.created_at AS marked_at
            FROM paper_marks m
            JOIN papers p ON p.id = m.paper_id
            {where}
            ORDER BY m.created_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def begin_triage_run(self, profile_name: str, provider: str, model: str) -> int:
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO llm_triage_runs(profile_name, provider, model, started_at, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                (profile_name, provider, model, utc_now(), "running"),
            )
            return int(cur.lastrowid)

    def finish_triage_run(
        self,
        run_id: int,
        status: str,
        total_count: int = 0,
        success_count: int = 0,
        failed_count: int = 0,
        skipped_count: int = 0,
        cache_hit_count: int = 0,
        error: str | None = None,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """
                UPDATE llm_triage_runs
                SET finished_at=?, status=?, total_count=?, success_count=?, failed_count=?,
                    skipped_count=?, cache_hit_count=?, error=?
                WHERE id=?
                """,
                (utc_now(), status, total_count, success_count, failed_count, skipped_count, cache_hit_count, error, run_id),
            )

    def save_llm_triage_result(
        self,
        paper_id: int,
        profile_name: str,
        provider: str,
        model: str,
        result: LLMTriageResult,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO llm_triage_results(
                    paper_id, profile_name, provider, model, relevance_score, novelty_score,
                    practical_value_score, composite_score, priority, tags_json, one_line_summary,
                    reason, concerns_json, suggested_action, raw_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id, profile_name, provider, model) DO UPDATE SET
                    relevance_score=excluded.relevance_score,
                    novelty_score=excluded.novelty_score,
                    practical_value_score=excluded.practical_value_score,
                    composite_score=excluded.composite_score,
                    priority=excluded.priority,
                    tags_json=excluded.tags_json,
                    one_line_summary=excluded.one_line_summary,
                    reason=excluded.reason,
                    concerns_json=excluded.concerns_json,
                    suggested_action=excluded.suggested_action,
                    raw_json=excluded.raw_json,
                    created_at=excluded.created_at
                """,
                (
                    paper_id,
                    profile_name,
                    provider,
                    model,
                    result.relevance_score,
                    result.novelty_score,
                    result.practical_value_score,
                    result.composite_score,
                    result.priority,
                    json.dumps(result.tags, ensure_ascii=False),
                    result.one_line_summary,
                    result.reason,
                    json.dumps(result.concerns, ensure_ascii=False),
                    result.suggested_action,
                    json.dumps(result.raw, ensure_ascii=False),
                    utc_now(),
                ),
            )

    def save_triage_failure(self, paper_id: int, profile_name: str, provider: str, model: str, error: str) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO llm_triage_failures(paper_id, profile_name, provider, model, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (paper_id, profile_name, provider, model, error[:4000], utc_now()),
            )

    def list_triage_failures(self, profile_name: str | None = None, limit: int = 50) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_name:
            clauses.append("f.profile_name = ?")
            params.append(profile_name)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"""
            SELECT p.*, f.profile_name, f.provider, f.model, f.error, f.created_at AS failure_at
            FROM llm_triage_failures f
            JOIN papers p ON p.id = f.paper_id
            {where}
            ORDER BY f.created_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def list_llm_triage_results(
        self,
        profile_name: str,
        provider: str | None = None,
        model: str | None = None,
        priority: str | None = None,
        suggested_action: str | None = None,
        tag: str | None = None,
        since: str | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        clauses = ["t.profile_name = ?"]
        params: list[Any] = [profile_name]
        if provider:
            clauses.append("t.provider = ?")
            params.append(provider)
        if model:
            clauses.append("t.model = ?")
            params.append(model)
        if priority:
            clauses.append("t.priority = ?")
            params.append(priority)
        if suggested_action:
            clauses.append("t.suggested_action = ?")
            params.append(suggested_action)
        if tag:
            clauses.append("t.tags_json LIKE ?")
            params.append(f'%"{tag}"%')
        if since:
            clauses.append("p.published_at >= ?")
            params.append(since)
        where = " AND ".join(clauses)
        sql = f"""
            SELECT p.*,
                   t.relevance_score, t.novelty_score, t.practical_value_score,
                   t.composite_score AS llm_composite_score, t.priority AS llm_priority,
                   t.tags_json AS llm_tags_json, t.one_line_summary,
                   t.reason AS llm_reason, t.concerns_json, t.suggested_action,
                   t.provider AS llm_provider, t.model AS llm_model, t.created_at AS llm_triaged_at,
                   (SELECT group_concat(label, ',') FROM paper_marks m WHERE m.paper_id = p.id) AS marks_csv
            FROM papers p
            JOIN llm_triage_results t ON t.paper_id = p.id
            WHERE {where}
            ORDER BY t.composite_score DESC, p.published_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def list_report_papers(self, profile_name: str, since: str | None = None, limit: int = 80) -> list[sqlite3.Row]:
        clauses = ["s.profile_name = ?"]
        params: list[Any] = [profile_name]
        if since:
            clauses.append("p.published_at >= ?")
            params.append(since)
        where = " AND ".join(clauses)
        sql = f"""
            SELECT p.*, s.score, s.priority, s.tags_json, s.reason,
                   s.matched_positive_json, s.matched_negative_json, s.scored_at,
                   t.relevance_score, t.novelty_score, t.practical_value_score,
                   t.composite_score AS llm_composite_score, t.priority AS llm_priority,
                   t.tags_json AS llm_tags_json, t.one_line_summary,
                   t.reason AS llm_reason, t.concerns_json, t.suggested_action,
                   t.provider AS llm_provider, t.model AS llm_model, t.created_at AS llm_triaged_at,
                   (SELECT group_concat(label, ',') FROM paper_marks m WHERE m.paper_id = p.id) AS marks_csv
            FROM papers p
            JOIN paper_scores s ON s.paper_id = p.id AND s.profile_name = ?
            LEFT JOIN llm_triage_results t
              ON t.paper_id = p.id
             AND t.profile_name = s.profile_name
             AND t.created_at = (
                 SELECT MAX(t2.created_at)
                 FROM llm_triage_results t2
                 WHERE t2.paper_id = p.id AND t2.profile_name = s.profile_name
             )
            WHERE {where}
            ORDER BY s.score DESC, p.published_at DESC
            LIMIT ?
        """
        params = [profile_name] + params + [limit]
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def add_core_paper(
        self,
        *,
        title: str,
        aliases: list[str] | None = None,
        topic: str | None = None,
        importance: float = 0.5,
        source: str | None = None,
        source_id: str | None = None,
        doi: str | None = None,
        semantic_scholar_id: str | None = None,
        openalex_id: str | None = None,
        notes: str | None = None,
        active: bool = True,
    ) -> int:
        now = utc_now()
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO core_papers(
                    title, aliases_json, topic, importance, source, source_id, doi,
                    semantic_scholar_id, openalex_id, notes, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(title, topic) DO UPDATE SET
                    aliases_json=excluded.aliases_json,
                    importance=excluded.importance,
                    source=excluded.source,
                    source_id=excluded.source_id,
                    doi=excluded.doi,
                    semantic_scholar_id=excluded.semantic_scholar_id,
                    openalex_id=excluded.openalex_id,
                    notes=excluded.notes,
                    active=excluded.active,
                    updated_at=excluded.updated_at
                RETURNING id
                """,
                (
                    title,
                    json.dumps(aliases or [], ensure_ascii=False),
                    topic,
                    max(0.0, min(1.0, float(importance))),
                    source,
                    source_id,
                    doi,
                    semantic_scholar_id,
                    openalex_id,
                    notes,
                    1 if active else 0,
                    now,
                    now,
                ),
            )
            return int(cur.fetchone()["id"])

    def list_core_papers(self, topic: str | None = None, active_only: bool = True, limit: int = 200) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if topic:
            clauses.append("topic = ?")
            params.append(topic)
        if active_only:
            clauses.append("active = 1")
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"SELECT * FROM core_papers {where} ORDER BY importance DESC, topic, title LIMIT ?"
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def import_core_papers(self, core_cfg: dict[str, Any]) -> int:
        count = 0
        for topic, items in (core_cfg or {}).items():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, str):
                    self.add_core_paper(title=item, topic=str(topic), importance=0.7)
                    count += 1
                elif isinstance(item, dict) and item.get("title"):
                    self.add_core_paper(
                        title=str(item["title"]),
                        aliases=[str(x) for x in (item.get("aliases") or [])],
                        topic=str(item.get("topic") or topic),
                        importance=float(item.get("importance", 0.7)),
                        source=item.get("source"),
                        source_id=item.get("source_id"),
                        doi=item.get("doi"),
                        semantic_scholar_id=item.get("semantic_scholar_id"),
                        openalex_id=item.get("openalex_id"),
                        notes=item.get("notes"),
                        active=bool(item.get("active", True)),
                    )
                    count += 1
        return count


    def get_paper_by_id(self, paper_id: int) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()

    def search_papers(
        self,
        query: str | None = None,
        *,
        source: str | None = None,
        mark: str | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if query:
            like = f"%{query}%"
            clauses.append("(p.title LIKE ? OR p.abstract LIKE ? OR p.source_id LIKE ?)")
            params.extend([like, like, like])
        if source:
            clauses.append("p.source = ?")
            params.append(source)
        if mark:
            clauses.append("EXISTS (SELECT 1 FROM paper_marks m WHERE m.paper_id = p.id AND m.label = ?)")
            params.append(mark)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"""
            SELECT p.*, (SELECT group_concat(label, ',') FROM paper_marks m WHERE m.paper_id = p.id) AS marks_csv
            FROM papers p {where}
            ORDER BY COALESCE(p.published_at, p.updated_at, p.created_at) DESC
            LIMIT ?
        """
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(sql, params).fetchall())

    def upsert_paper_file(
        self,
        *,
        path: str | Path,
        paper_id: int | None = None,
        sha256: str | None = None,
        size_bytes: int | None = None,
        file_type: str | None = None,
        ctime: str | None = None,
        mtime: str | None = None,
        parse_status: str = "pending",
        error_msg: str | None = None,
    ) -> tuple[int, bool]:
        now = utc_now()
        path_s = str(Path(path))
        with self.connect() as con:
            existing = con.execute("SELECT id FROM paper_files WHERE path=?", (path_s,)).fetchone()
            if existing:
                con.execute(
                    """
                    UPDATE paper_files
                    SET paper_id=COALESCE(?, paper_id), sha256=?, size_bytes=?, file_type=?, ctime=?, mtime=?,
                        parse_status=?, error_msg=?
                    WHERE id=?
                    """,
                    (paper_id, sha256, size_bytes, file_type, ctime, mtime, parse_status, error_msg, int(existing["id"])),
                )
                return int(existing["id"]), False
            cur = con.execute(
                """
                INSERT INTO paper_files(path, paper_id, sha256, size_bytes, file_type, ctime, mtime, discovered_at, parse_status, error_msg)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (path_s, paper_id, sha256, size_bytes, file_type, ctime, mtime, now, parse_status, error_msg),
            )
            return int(cur.lastrowid), True

    def list_files(
        self,
        paper_id: int | None = None,
        *,
        q: str | None = None,
        parse_status: str | None = None,
        limit: int = 100,
    ) -> list[sqlite3.Row]:
        params: list[Any] = []
        clauses: list[str] = []
        if paper_id is not None:
            clauses.append("f.paper_id=?")
            params.append(paper_id)
        if q:
            like = f"%{q}%"
            clauses.append("(f.path LIKE ? OR p.title LIKE ? OR p.source_id LIKE ?)")
            params.extend([like, like, like])
        if parse_status:
            clauses.append("f.parse_status=?")
            params.append(parse_status)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(f"""
                SELECT f.*, disk_path(f.path,f.managed_rel) AS disk_path, p.title AS paper_title, p.source, p.source_id,
                       (SELECT r.backend FROM paper_parse_runs r WHERE r.file_id=f.id
                        AND f.parse_status != 'pending' ORDER BY r.id DESC LIMIT 1) AS last_backend
                FROM paper_files f LEFT JOIN papers p ON p.id = f.paper_id
                {where}
                ORDER BY f.discovered_at DESC LIMIT ?
            """, params).fetchall())

    def get_file(self, file_id: int) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute("""
                SELECT f.*, disk_path(f.path,f.managed_rel) AS disk_path, p.title AS paper_title, p.source, p.source_id,
                       (SELECT r.backend FROM paper_parse_runs r WHERE r.file_id=f.id
                        AND f.parse_status != 'pending' ORDER BY r.id DESC LIMIT 1) AS last_backend
                FROM paper_files f LEFT JOIN papers p ON p.id = f.paper_id
                WHERE f.id=?
            """, (file_id,)).fetchone()

    def create_parse_run(
        self,
        *,
        file_id: int,
        paper_id: int | None,
        backend: str,
        status: str,
        quality_score: float | None = None,
        page_count: int = 0,
        text_chars: int = 0,
        markdown_path: str | None = None,
        text_path: str | None = None,
        json_path: str | None = None,
        error_msg: str | None = None,
        diagnostics: dict[str, Any] | None = None,
        connection=None,
    ) -> int:
        with nullcontext(connection) if connection is not None else self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO paper_parse_runs(file_id, paper_id, backend, status, quality_score, page_count, text_chars,
                                             markdown_path, text_path, json_path, diagnostics_json, error_msg, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id, paper_id, backend, status, quality_score, page_count, text_chars,
                    markdown_path, text_path, json_path,
                    json.dumps(diagnostics or {}, ensure_ascii=False),
                    error_msg, utc_now(),
                ),
            )
            con.execute("UPDATE paper_files SET parse_status=?, error_msg=? WHERE id=?", (status, error_msg, file_id))
            return int(cur.lastrowid)

    def save_pages(self, parse_run_id: int, *, paper_id: int | None, file_id: int, pages: list[dict[str, Any]], connection=None) -> None:
        with nullcontext(connection) if connection is not None else self.connect() as con:
            for page in pages:
                con.execute(
                    """
                    INSERT OR REPLACE INTO paper_pages(parse_run_id, paper_id, file_id, page_no, text, markdown, screenshot_path, blocks_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parse_run_id,
                        paper_id,
                        file_id,
                        int(page.get("page_no", 0)),
                        page.get("text"),
                        page.get("markdown"),
                        page.get("screenshot_path"),
                        json.dumps(page.get("blocks") or [], ensure_ascii=False),
                    ),
                )

    def replace_chunks(self, parse_run_id: int, *, paper_id: int | None, file_id: int, chunks: list[dict[str, Any]], connection=None) -> None:
        with nullcontext(connection) if connection is not None else self.connect() as con:
            con.execute("DELETE FROM paper_chunks WHERE parse_run_id=?", (parse_run_id,))
            for ch in chunks:
                text = str(ch.get("text") or "").strip()
                if not text:
                    continue
                con.execute(
                    """
                    INSERT INTO paper_chunks(paper_id, file_id, parse_run_id, page_start, page_end, section_path, text, token_count, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        paper_id,
                        file_id,
                        parse_run_id,
                        ch.get("page_start"),
                        ch.get("page_end"),
                        ch.get("section_path"),
                        text,
                        int(ch.get("token_count") or len(text.split())),
                        utc_now(),
                    ),
                )

    def search_chunks(self, query: str, *, paper_id: int | None = None, limit: int = 20) -> list[sqlite3.Row]:
        # FTS5 MATCH has its own query grammar; fallback to LIKE when user input contains operators or FTS is unhappy.
        params: list[Any] = [query]
        where = ""
        if paper_id is not None:
            where = "AND c.paper_id=?"
            params.append(paper_id)
        params.append(limit)
        fts_sql = f"""
            SELECT c.*, p.title AS paper_title, p.source, p.source_id, bm25(paper_chunks_fts) AS rank
            FROM paper_chunks_fts f
            JOIN paper_chunks c ON c.id = f.rowid
            LEFT JOIN papers p ON p.id = c.paper_id
            WHERE paper_chunks_fts MATCH ? {where}
            ORDER BY rank LIMIT ?
        """
        with self.connect() as con:
            try:
                return list(con.execute(fts_sql, params).fetchall())
            except sqlite3.Error:
                like = f"%{query}%"
                params2: list[Any] = [like]
                where2 = ""
                if paper_id is not None:
                    where2 = "AND c.paper_id=?"
                    params2.append(paper_id)
                params2.append(limit)
                return list(con.execute(f"""
                    SELECT c.*, p.title AS paper_title, p.source, p.source_id, 0.0 AS rank
                    FROM paper_chunks c LEFT JOIN papers p ON p.id = c.paper_id
                    WHERE c.text LIKE ? {where2}
                    ORDER BY c.created_at DESC LIMIT ?
                """, params2).fetchall())

    def list_parse_runs(
        self,
        *,
        paper_id: int | None = None,
        file_id: int | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if paper_id is not None:
            clauses.append("r.paper_id=?")
            params.append(paper_id)
        if file_id is not None:
            clauses.append("r.file_id=?")
            params.append(file_id)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(f"""
                SELECT r.*, f.path, p.title AS paper_title
                FROM paper_parse_runs r
                JOIN paper_files f ON f.id = r.file_id
                LEFT JOIN papers p ON p.id = r.paper_id
                {where}
                ORDER BY r.created_at DESC LIMIT ?
            """, params).fetchall())

    def get_parse_run(self, run_id: int) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute("""
                SELECT r.*, f.path, p.title AS paper_title
                FROM paper_parse_runs r
                JOIN paper_files f ON f.id = r.file_id
                LEFT JOIN papers p ON p.id = r.paper_id
                WHERE r.id=?
            """, (run_id,)).fetchone()

    def list_pages(
        self,
        *,
        parse_run_id: int | None = None,
        paper_id: int | None = None,
        file_id: int | None = None,
        limit: int = 200,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if parse_run_id is not None:
            clauses.append("pg.parse_run_id=?")
            params.append(parse_run_id)
        if paper_id is not None:
            clauses.append("pg.paper_id=?")
            params.append(paper_id)
        if file_id is not None:
            clauses.append("pg.file_id=?")
            params.append(file_id)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(f"""
                SELECT pg.*, p.title AS paper_title
                FROM paper_pages pg
                LEFT JOIN papers p ON p.id = pg.paper_id
                {where}
                ORDER BY pg.parse_run_id DESC, pg.page_no ASC LIMIT ?
            """, params).fetchall())

    def get_page(self, page_id: int) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute("""
                SELECT pg.*, p.title AS paper_title
                FROM paper_pages pg LEFT JOIN papers p ON p.id = pg.paper_id
                WHERE pg.id=?
            """, (page_id,)).fetchone()

    def list_chunks(
        self,
        *,
        paper_id: int | None = None,
        file_id: int | None = None,
        parse_run_id: int | None = None,
        limit: int = 200,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if paper_id is not None:
            clauses.append("c.paper_id=?")
            params.append(paper_id)
        if file_id is not None:
            clauses.append("c.file_id=?")
            params.append(file_id)
        if parse_run_id is not None:
            clauses.append("c.parse_run_id=?")
            params.append(parse_run_id)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(f"""
                SELECT c.*, p.title AS paper_title, p.source, p.source_id
                FROM paper_chunks c LEFT JOIN papers p ON p.id = c.paper_id
                {where}
                ORDER BY c.id ASC LIMIT ?
            """, params).fetchall())

    def mark_paper_by_id(self, paper_id: int, label: str, note: str | None = None) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO paper_marks(paper_id, label, note, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(paper_id, label) DO UPDATE SET note=excluded.note, created_at=excluded.created_at
                """,
                (paper_id, label, note, utc_now()),
            )

    def dashboard_counts(self) -> dict[str, int]:
        with self.connect() as con:
            row = con.execute("""
                SELECT
                  (SELECT COUNT(*) FROM papers) AS papers,
                  (SELECT COUNT(*) FROM papers WHERE source LIKE 'conf:%') AS conference_papers,
                  (SELECT COUNT(*) FROM paper_files) AS files,
                  (SELECT COUNT(*) FROM paper_chunks) AS chunks,
                  (SELECT COUNT(*) FROM paper_parse_runs WHERE status='success') AS parse_success,
                  (SELECT COUNT(*) FROM paper_parse_runs WHERE status='failed') AS parse_failed,
                  (SELECT COUNT(*) FROM jobs WHERE status IN ('pending','running')) AS active_jobs,
                  (SELECT COUNT(*) FROM paper_marks WHERE label='deep_read') AS deep_read,
                  (SELECT COUNT(*) FROM paper_marks WHERE label='core_candidate') AS core_candidate,
                  (SELECT COUNT(*) FROM paper_scores) AS scored_papers,
                  (SELECT COUNT(*) FROM paper_scores WHERE priority='high') AS high_scored,
                  (SELECT COUNT(*) FROM llm_triage_results) AS triaged_papers,
                  (SELECT COUNT(*) FROM paper_reading_cards) AS reading_cards
            """).fetchone()
            return {k: int(row[k] or 0) for k in row.keys()}


    def upsert_reading_card(
        self,
        *,
        paper_id: int,
        profile_name: str = "default",
        status: str = "draft",
        source: str = "template",
        template_version: str = "reading-card-v1",
        summary: str | None = None,
        sections: list[dict[str, Any]] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        notes: str | None = None,
    ) -> int:
        now = utc_now()
        with self.connect() as con:
            cur = con.execute(
                """
                INSERT INTO paper_reading_cards(
                    paper_id, profile_name, status, source, template_version,
                    summary, sections_json, evidence_json, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id, profile_name) DO UPDATE SET
                    status=excluded.status,
                    source=excluded.source,
                    template_version=excluded.template_version,
                    summary=excluded.summary,
                    sections_json=excluded.sections_json,
                    evidence_json=excluded.evidence_json,
                    notes=excluded.notes,
                    updated_at=excluded.updated_at
                RETURNING id
                """,
                (
                    paper_id,
                    profile_name,
                    status,
                    source,
                    template_version,
                    summary,
                    json.dumps(sections or [], ensure_ascii=False),
                    json.dumps(evidence or [], ensure_ascii=False),
                    notes,
                    now,
                    now,
                ),
            )
            return int(cur.fetchone()["id"])

    def get_reading_card(self, paper_id: int, profile_name: str = "default") -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute(
                """
                SELECT c.*, p.title AS paper_title, p.source, p.source_id
                FROM paper_reading_cards c
                JOIN papers p ON p.id = c.paper_id
                WHERE c.paper_id=? AND c.profile_name=?
                """,
                (paper_id, profile_name),
            ).fetchone()

    def list_reading_cards(self, profile_name: str | None = None, limit: int = 100) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_name:
            clauses.append("c.profile_name=?")
            params.append(profile_name)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(limit)
        with self.connect() as con:
            return list(con.execute(f"""
                SELECT c.*, p.title AS paper_title, p.source, p.source_id, p.published_at
                FROM paper_reading_cards c
                JOIN papers p ON p.id = c.paper_id
                {where}
                ORDER BY c.updated_at DESC LIMIT ?
            """, params).fetchall())

    def create_job(self, kind: str, input_data: dict[str, Any] | None = None, status: str = "pending") -> int:
        with self.connect() as con:
            cur = con.execute(
                "INSERT INTO jobs(kind, status, input_json, created_at) VALUES (?, ?, ?, ?)",
                (kind, status, json.dumps(input_data or {}, ensure_ascii=False), utc_now()),
            )
            return int(cur.lastrowid)

    def update_job(self, job_id: int, *, status: str, progress: float | None = None, result: dict[str, Any] | None = None, error_msg: str | None = None) -> None:
        now = utc_now()
        with self.connect() as con:
            con.execute(
                """
                UPDATE jobs
                SET status=?, progress=COALESCE(?, progress), result_json=COALESCE(?, result_json),
                    error_msg=?, started_at=COALESCE(started_at, ?), finished_at=CASE WHEN ? IN ('success','failed','cancelled') THEN ? ELSE finished_at END
                WHERE id=?
                """,
                (status, progress, json.dumps(result, ensure_ascii=False) if result is not None else None, error_msg, now, status, now, job_id),
            )

    def list_jobs(self, limit: int = 50) -> list[sqlite3.Row]:
        with self.connect() as con:
            return list(con.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall())

    def record_agent_event(
        self,
        *,
        agent_id: str | None,
        tool_name: str,
        request: dict[str, Any] | None,
        response: dict[str, Any] | None,
        status: str,
        error_msg: str | None = None,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO agent_events(agent_id, tool_name, request_json, response_json, status, error_msg, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent_id,
                    tool_name,
                    json.dumps(request or {}, ensure_ascii=False),
                    json.dumps(response or {}, ensure_ascii=False),
                    status,
                    error_msg,
                    utc_now(),
                ),
            )

    def paper_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for key in [
            "authors_json",
            "categories_json",
            "tags_json",
            "matched_positive_json",
            "matched_negative_json",
            "raw_json",
            "llm_tags_json",
            "concerns_json",
            "aliases_json",
            "input_json",
            "result_json",
            "request_json",
            "response_json",
            "blocks_json",
            "diagnostics_json",
            "sections_json",
            "evidence_json",
        ]:
            if key in d and d[key] is not None:
                out_key = key.removesuffix("_json")
                try:
                    d[out_key] = json.loads(d[key])
                except json.JSONDecodeError:
                    d[out_key] = d[key]
        if "marks_csv" in d:
            d["marks"] = [x for x in str(d.get("marks_csv") or "").split(",") if x]
        return d
