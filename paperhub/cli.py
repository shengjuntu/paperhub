"""PaperHub workspace administration."""

from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from typing import Any
from litreview_runtime.db import LitReviewDB
from .config import db_path, load as load_base
from .plugins import timeline as tl
from .discovery import index, store


def load(path):
    cfg = load_base(path)
    db = LitReviewDB(db_path(cfg))
    db.init()
    store.init(db)
    return cfg


def cmd_workspace(args):
    import yaml

    root = Path(args.directory).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    config = root / "paperhub.yaml"
    if args.cmd == "snapshot":
        source_path = db_path(load(args.config))
        from contextlib import closing
        import sqlite3
        from tempfile import TemporaryDirectory
        from .storage import readonly

        target = root / "litreview.sqlite3"
        if config.exists() or target.exists():
            raise ValueError("快照目标必须是新目录")
        with TemporaryDirectory(dir=root) as tmp, closing(readonly(source_path, workspace=True)) as source:
            source.execute("SELECT id,source,source_id FROM papers LIMIT 0")
            snapshot = Path(tmp) / "snapshot.sqlite3"
            with closing(sqlite3.connect(snapshot)) as dest:
                source.backup(dest)
                dest.row_factory = sqlite3.Row
                from .vault.files import snapshot as copy_vault

                copy_vault(dest, Path(source_path).resolve().parent, root)
                if dest.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='train_tasks'"
                ).fetchone():
                    # A copied workspace must not automatically dispatch the original cloud request.
                    dest.execute("""UPDATE jobs SET status='failed',error_msg='来自工作区副本，请核对原工作区及远端状态后恢复'
                         WHERE kind='bailian_sft' AND status IN ('pending','running')""")
                    dest.execute("""UPDATE train_tasks SET remote=json_set(coalesce(remote,'{}'),'$.submitting',json('true'))
                         WHERE id IN (SELECT id FROM jobs WHERE kind='bailian_sft' AND error_msg LIKE '来自工作区副本%')
                         AND json_extract(remote,'$.job_id') IS NULL""")
                    dest.commit()
                # Search editions are rebuildable and refer to files in the original workspace.
                dest.execute("DELETE FROM search_active")
                dest.execute("DELETE FROM search_editions")
                dest.execute("DELETE FROM harvest_schedules")
                dest.execute(
                    "UPDATE jobs SET status='failed',error_msg='快照不继续执行原工作区排队任务' WHERE status IN ('pending','running')"
                )
                dest.commit()
                from .reviews.evidence import copy_referenced_pdfs

                copy_referenced_pdfs(dest, LitReviewDB(source_path), LitReviewDB(target))
            snapshot.rename(target)

    if not config.exists():
        with config.open("x", encoding="utf-8") as stream:
            yaml.safe_dump(
                {
                    "storage": {
                        "workspace_relative": True,
                        "db_path": "litreview.sqlite3",
                        "report_dir": "reports",
                    },
                    "paperhub": {},
                },
                stream,
                allow_unicode=True,
            )
    cfg = load(str(config))
    _out({"config": str(config), "db": db_path(cfg)})
    return 0


def _out(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def cmd_init(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    db = LitReviewDB(db_path(cfg))
    print(f"config: {cfg.get('config_path')}")
    print(f"db ready: {db.path}")
    return 0


def cmd_read(args):
    db = LitReviewDB(db_path(load(args.config)))
    if args.cmd == "timeline":
        _out(tl.timeline(db, args.granularity, args.basis))
        return 0
    if args.cmd == "status":
        _out({"counts": db.dashboard_counts(), "index": index.edition(db)})
        return 0
    if args.cmd == "index":
        _out(
            {
                "job_id": store.enqueue(
                    db, "search_build", dict(clusters=args.clusters, parse_pending=args.parse_pending, mode="legacy" if args.clusters is not None else "incremental")
                )
            }
        )
        return 0
    path = index.edition(db)
    if not path or not Path(path).is_file():
        _out({"message": "请在索引管理中建立索引", "results": []})
        return 0
    if args.cmd == "clusters":
        _out(index.clusters(path))
    else:
        _out(
            index.search_file(
                path,
                args.query,
                page=args.page,
                page_size=args.page_size,
                cluster=args.cluster,
                year_from=args.year_from,
                year_to=args.year_to,
            )
        )
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import os

    os.environ["PAPERHUB_PORT"] = str(args.port)
    if args.config:
        os.environ["PAPERHUB_CONFIG"] = args.config
    from .server import main

    main()
    return 0


def cmd_collect(args):
    from .harvest import store

    db = LitReviewDB(db_path(load(args.config)))
    store.init(db)
    if args.cmd == "collect":
        request = store.Request.model_validate_json(Path(args.request).read_text(encoding="utf-8-sig"))
        _out({"job_id": store.submit(db, request)})
    elif args.cmd == "collect-retry":
        store.retry(db, args.job_id)
        _out({"job_id": args.job_id})
    else:
        _out(store.jobs(db, args.job_id))
    return 0


def cmd_training_export(args):
    from .training import store

    db = LitReviewDB(db_path(load(args.config)))
    store.init(db)
    with db.connect() as c:
        body = store.export(c, store.dataset(c, args.dataset), args.split, args.format)
    if args.output:
        with Path(args.output).open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(body)
    else:
        sys.stdout.buffer.write(body.encode("utf-8"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="paperhub", description="统一论文管理系统")
    p.add_argument("--config", default=None, help="config.yaml 路径")
    sub = p.add_subparsers(dest="cmd", required=True)

    ex = sub.add_parser("training-export", help="导出固定版本的数据集分区")
    ex.add_argument("dataset", type=int)
    ex.add_argument("--split", choices=("train", "validation", "test"), required=True)
    ex.add_argument("--format", choices=("alpaca", "chatml"), default="chatml")
    ex.add_argument("--output", help="输出到新文件；省略时写入标准输出")
    ws = sub.add_parser("workspace", help="创建或打开独立工作区")
    ws.add_argument("directory")
    sub.add_parser("snapshot", help="将当前工作区备份到新目录").add_argument("directory")
    sub.add_parser("collect", help="提交采集任务").add_argument("request", help="UTF-8 JSON 请求文件")
    sub.add_parser("collect-status", help="查询采集批次").add_argument("job_id", nargs="?", type=int)
    sub.add_parser("collect-retry", help="重试失败批次").add_argument("job_id", type=int)
    sub.add_parser("init", help="初始化配置与数据库")
    job = sub.add_parser("index", help="提交工作区索引任务")
    job.add_argument("--clusters", type=int, choices=range(201), metavar="0..200")
    job.add_argument("--parse-pending", action="store_true")
    ps = sub.add_parser("search", help="全文检索")
    ps.add_argument("query")
    ps.add_argument("--page", type=int, default=1)
    ps.add_argument("--page-size", type=int, default=20)
    ps.add_argument("--cluster", type=int, default=None)
    ps.add_argument("--year-from", type=int, default=None)
    ps.add_argument("--year-to", type=int, default=None)
    sub.add_parser("clusters", help="主题聚类")
    pt = sub.add_parser("timeline", help="论文时间线")
    pt.add_argument("--granularity", default="month", choices=["day", "week", "month", "year"])
    pt.add_argument("--basis", default="added", choices=["added", "modified", "published"])
    psv = sub.add_parser("serve", help="启动服务器")
    psv.add_argument("--port", type=int, default=8730)
    sub.add_parser("status", help="查看工作区状态")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "training-export": cmd_training_export,
        "collect": cmd_collect,
        "collect-status": cmd_collect,
        "collect-retry": cmd_collect,
        "workspace": cmd_workspace,
        "snapshot": cmd_workspace,
        "init": cmd_init,
        "serve": cmd_serve,
        **{k: cmd_read for k in ("search", "clusters", "timeline", "status", "index")},
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
