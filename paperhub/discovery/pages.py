"""Resolve page text from one revision of one file, including targeted parse runs."""


def current_pages(c, paper_id, limit=None):
    files = c.execute(
        """SELECT f.id,f.path,f.size_bytes,max(r.id) newest FROM paper_files f
      JOIN paper_parse_runs r ON r.file_id=f.id WHERE f.paper_id=? AND f.parse_status<>'pending'
      AND r.status='success' GROUP BY f.id ORDER BY newest DESC,f.id""",
        (paper_id,),
    ).fetchall()
    for f in files:
        rows = c.execute(
            """WITH applicable AS (
          SELECT r.id FROM paper_parse_runs r JOIN paper_parse_runs last ON last.id=:newest WHERE r.file_id=:fid AND r.status='success'
          AND json_extract(r.diagnostics_json,'$.file_revision') IS json_extract(last.diagnostics_json,'$.file_revision')
          AND (json_extract(r.diagnostics_json,'$.file_sha256') IS NULL OR json_extract(last.diagnostics_json,'$.file_sha256') IS NULL
               OR json_extract(r.diagnostics_json,'$.file_sha256')=json_extract(last.diagnostics_json,'$.file_sha256'))
        ), chosen AS (
          SELECT pg.page_no,max(pg.parse_run_id) run FROM paper_pages pg JOIN applicable a ON a.id=pg.parse_run_id
          GROUP BY pg.page_no
        ) SELECT p.page_no,p.text,p.parse_run_id FROM chosen JOIN paper_pages p
          ON p.parse_run_id=chosen.run AND p.page_no=chosen.page_no
          WHERE length(trim(p.text))>0 ORDER BY p.page_no LIMIT :lim""",
            {"fid": f["id"], "newest": f["newest"], "lim": limit or -1},
        ).fetchall()
        if rows:
            return f, rows
    return None, []
