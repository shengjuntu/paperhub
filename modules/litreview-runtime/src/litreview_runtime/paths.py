from __future__ import annotations

import shutil
import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """Writable application root.

    Source run: repository root.
    Frozen run: executable folder.
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resource_root() -> Path:
    """Read-only bundled resource root, compatible with PyInstaller onefile."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return app_root()


def package_resource_root() -> Path:
    # Resources placed inside the Python package for editable/source runs.
    return Path(__file__).resolve().parent


def runtime_dir() -> Path:
    p = app_root() / "runtime"
    p.mkdir(parents=True, exist_ok=True)
    return p


def data_dir() -> Path:
    p = app_root() / "data"
    p.mkdir(parents=True, exist_ok=True)
    return p


def config_dir() -> Path:
    p = app_root() / "config"
    p.mkdir(parents=True, exist_ok=True)
    return p


def logs_dir() -> Path:
    p = runtime_dir() / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def parse_dir() -> Path:
    p = runtime_dir() / "parse"
    p.mkdir(parents=True, exist_ok=True)
    return p


def files_dir() -> Path:
    p = runtime_dir() / "files"
    p.mkdir(parents=True, exist_ok=True)
    return p


def default_db_path() -> Path:
    return data_dir() / "litreview.sqlite3"


def web_templates_dir() -> Path:
    candidates = [
        resource_root() / "web" / "templates",
        package_resource_root() / "web" / "templates",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[-1]


def web_static_dir() -> Path:
    candidates = [
        resource_root() / "web" / "static",
        package_resource_root() / "web" / "static",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[-1]


def ensure_default_config() -> Path:
    dst = config_dir() / "config.example.yaml"
    if dst.exists():
        return dst
    src = app_root() / "config" / "config.example.yaml"
    pkg = package_resource_root().parent.parent / "config" / "config.example.yaml"
    for candidate in [src, pkg]:
        if candidate.exists() and candidate != dst:
            shutil.copyfile(candidate, dst)
            return dst
    dst.write_text("storage:\n  db_path: data/litreview.sqlite3\n", encoding="utf-8")
    return dst
