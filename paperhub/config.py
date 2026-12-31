"""Path and storage configuration for the current workspace."""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = Path(__file__).resolve().parent

DEFAULT: dict[str, Any] = {
    "storage": {
        "db_path": "data/litreview.sqlite3",
        "report_dir": "data/reports",
    },
    "paperhub": {},
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> None:
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


def default_config_path() -> Path:
    return ROOT / "config" / "config.yaml"


def load(config_path: str | None = None) -> dict[str, Any]:
    """Load merged config (defaults + YAML)."""
    import yaml

    cfg = copy.deepcopy(DEFAULT)
    path = config_path or os.environ.get("PAPERHUB_CONFIG") or str(default_config_path())
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"工作区配置不存在：{p}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    _deep_merge(cfg, data)
    cfg["config_path"] = str(p.resolve())
    if cfg["storage"].get("workspace_relative"):
        for key in ("db_path", "report_dir"):
            cfg["storage"][key] = str((p.resolve().parent / cfg["storage"][key]).resolve())
    return cfg


def db_path(cfg: dict[str, Any]) -> str:
    p = cfg.get("storage", {}).get("db_path", "data/litreview.sqlite3")
    if not os.path.isabs(p):
        p = str((ROOT / p).resolve())
    return p


def report_dir(cfg: dict[str, Any]) -> Path:
    p = cfg.get("storage", {}).get("report_dir", "data/reports")
    d = Path(p) if os.path.isabs(p) else ROOT / p
    d.mkdir(parents=True, exist_ok=True)
    return d
