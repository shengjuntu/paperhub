"""Transactionally track revisions of index inputs, independently of wall clocks."""

from __future__ import annotations


def install(c):
    c.executescript("""
        CREATE TABLE IF NOT EXISTS search_policy(
            id INTEGER PRIMARY KEY CHECK(id=1), automatic INTEGER NOT NULL DEFAULT 1, threshold_bp INTEGER NOT NULL DEFAULT 500
            CHECK(threshold_bp BETWEEN 1 AND 10000));
        INSERT OR IGNORE INTO search_policy(id) VALUES(1);
        CREATE TABLE IF NOT EXISTS search_clock(id INTEGER PRIMARY KEY CHECK(id=1),seq INTEGER NOT NULL);
        INSERT OR IGNORE INTO search_clock VALUES(1,0);
        CREATE TABLE IF NOT EXISTS search_changes(paper INTEGER PRIMARY KEY,seq INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS search_change_range ON search_changes(seq);
    """)
    # A compact per-paper log supports multiple editions with different checkpoints.
    # URL, browser history, mtime, acquisition dates and access times do not change the text.
    for table, key, fields in (
        ("papers", "id", "title abstract published_at"),
        ("paper_files", "paper_id", "paper_id path size_bytes sha256 parse_status managed_rel"),
        ("paper_parse_runs", "paper_id", "paper_id file_id status diagnostics_json"),
        ("paper_pages", "paper_id", "paper_id file_id parse_run_id page_no text"),
    ):
        names = fields.split()
        for op in ("INSERT", "DELETE", "UPDATE"):
            clause = op
            when = "1"
            if op == "UPDATE":
                clause += " OF " + ",".join(names)
                when = " OR ".join(f"NEW.{x} IS NOT OLD.{x}" for x in names)
            refs = ["OLD"] if op == "DELETE" else ["NEW"]
            if op == "UPDATE" and key == "paper_id":
                refs.append("OLD")
            statements = []
            for ref in refs:
                paper = f"{ref}.{key}"
                if table in ("paper_parse_runs", "paper_pages"):
                    paper = f"coalesce({paper},(SELECT paper_id FROM paper_files WHERE id={ref}.file_id))"
                statements.append(f"""
                    INSERT INTO search_changes(paper,seq)
                    SELECT {paper},seq FROM search_clock WHERE id=1 AND {paper} IS NOT NULL
                    ON CONFLICT(paper) DO UPDATE SET seq=excluded.seq;
                """)
            c.execute(f"""CREATE TRIGGER IF NOT EXISTS search_{table}_{op}
                AFTER {clause} ON {table} WHEN {when}
                BEGIN
                    UPDATE search_clock SET seq=seq+1 WHERE id=1;
                    {"".join(statements)}
                END""")


def clock(c):
    return c.execute("SELECT seq FROM search_clock WHERE id=1").fetchone()[0]


def threshold(c):
    return c.execute("SELECT threshold_bp FROM search_policy WHERE id=1").fetchone()[0]


def dirty(c, after):
    return [r[0] for r in c.execute("SELECT paper FROM search_changes WHERE seq>? ORDER BY seq", (after,))]
