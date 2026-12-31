"""Open a workspace database read-only, including paths with spaces, # and Unicode."""

import sqlite3
from pathlib import Path


class IndexUnavailable(FileNotFoundError):
    pass


def readonly(path, *, workspace=False):
    if not path or not Path(path).is_file():
        raise IndexUnavailable("索引文件不可用。请在索引管理中重新构建。")
    con = None
    try:
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)

        if not workspace:
            con.execute("SELECT id,cluster,file_id,basis FROM docs LIMIT 0")
            con.execute("SELECT id,terms FROM cluster_terms LIMIT 0")
            con.execute("SELECT term,docid,tf FROM postings LIMIT 0")
            con.execute("SELECT term,df FROM terms LIMIT 0")
            con.execute("SELECT docid,doclen FROM docstats LIMIT 0")
            if not con.execute("SELECT value FROM meta WHERE key='N'").fetchone():
                raise sqlite3.DatabaseError("missing index metadata")
    except sqlite3.Error as e:
        if con is not None:
            con.close()
        raise IndexUnavailable("无法打开索引，请检查目录权限或重新构建。") from e
    con.row_factory = sqlite3.Row
    return con


def available(path):
    try:
        conn = readonly(path)
        conn.close()
        return True
    except IndexUnavailable:
        return False
