"""Create a local environment on first launch. Only the Python stdlib is required."""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
PACKAGES = ("modules/litreview-runtime", "modules/confgrab", ".")


def setup(force=False):
    digest = hashlib.sha256(str(ROOT).encode())
    for folder in PACKAGES:
        digest.update((ROOT / folder / "pyproject.toml").read_bytes())
    signature = digest.hexdigest()
    stamp = ENV / ".paperhub-ready"
    if not PYTHON.is_file():
        print("Creating a PaperHub virtual environment ...", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(ENV)], check=True)
    if not force and stamp.is_file() and stamp.read_text(encoding="ascii") == signature:
        return
    stamp.unlink(missing_ok=True)
    print("Installing PaperHub and dependencies ...", flush=True)
    subprocess.run(
        [
            str(PYTHON),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "-e",
            "./modules/litreview-runtime[server]",
            "-e",
            "./modules/confgrab",
            "-e",
            ".",
        ],
        check=True,
    )
    # Only install a binary wheel. Missing platform support must not prevent startup.
    has_liteparse = subprocess.run(
        [
            str(PYTHON),
            "-c",
            "from importlib.util import find_spec; raise SystemExit(find_spec('liteparse') is None)",
        ],
        check=False,
    )
    if has_liteparse.returncode:
        result = subprocess.run(
            [
                str(PYTHON),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--retries",
                "1",
                "--timeout",
                "15",
                "--only-binary=:all:",
                "liteparse==2.26.0",
            ],
            check=False,
        )
        if result.returncode:
            print("LiteParse unavailable, using built-in PyMuPDF.", flush=True)
    subprocess.run([str(PYTHON), "-m", "pip", "check"], check=True)
    stamp.write_text(signature, encoding="ascii")


def main():
    if sys.version_info < (3, 10):
        raise SystemExit(
            "PaperHub needs Python 3.10 or later. Python 3.12 is recommended."
        )
    parser = argparse.ArgumentParser(description="Start PaperHub")
    parser.add_argument("config", nargs="?", help="path to a workspace YAML file")
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--repair", action="store_true", help="run pip install again")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    config = args.config or os.getenv("PAPERHUB_CONFIG")
    if config:
        config = Path(config).expanduser().resolve()
        if not config.is_file():
            parser.error(f"Cannot read {config}")
        os.environ["PAPERHUB_CONFIG"] = str(config)
    if args.port is not None:
        if not 1 <= args.port <= 65535:
            parser.error("Choose a port from 1 to 65535")
        os.environ["PAPERHUB_PORT"] = str(args.port)
    os.environ["PYTHONUTF8"] = "1"
    os.chdir(ROOT)
    try:
        setup(args.repair)
    except subprocess.CalledProcessError as err:
        raise SystemExit(
            f"Setup failed ({err.returncode}). Check Python, venv and pip above."
        ) from err
    if args.setup_only:
        print("PaperHub is ready.")
        return 0
    command = [str(PYTHON), "-m", "paperhub.server"]
    if os.name != "nt":
        os.execv(str(PYTHON), command)
    return subprocess.call(command)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
