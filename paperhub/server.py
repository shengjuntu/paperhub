"""Serve one PaperHub workspace and its background workers."""

from __future__ import annotations

import os
from importlib.util import find_spec
from typing import Literal
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from litreview_runtime.db import LitReviewDB

from . import __version__
from .config import db_path, load
from .plugins import timeline
from .storage import IndexUnavailable


def create_app(config_path: str | None = None, db_path_arg: str | None = None) -> FastAPI:
    from litreview_runtime.server import create_app as base_app
    from .harvest.api import mount as harvest
    from .discovery.api import mount as discovery
    from .reviews.api import mount as reviews
    from .training.api import mount as training
    from .inbox import mount as inbox

    cfg = load(config_path)
    if db_path_arg:
        cfg["storage"]["db_path"] = str(Path(db_path_arg).resolve())
    db = LitReviewDB(db_path(cfg))
    app = base_app(cfg["config_path"], str(db.path))
    app.title = "PaperHub"
    app.version = __version__
    app.state.paperhub_harvest = True
    app.state.has_liteparse = find_spec("liteparse") is not None
    harvest(app, db)
    from .vault.api import mount as vault
    from .vault.recovery import mount as recovery

    vault(app, db)
    recovery(app, db)
    discovery(app, db, cfg)
    reviews(app, db, cfg)
    training(app, db, cfg)
    from . import reading
    from .supervise import supervise
    reading.install(db)
    supervise(app, db, "paperhub.reading")
    inbox(app, db)

    @app.exception_handler(IndexUnavailable)
    async def unavailable(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/v1/hub/overview")
    def overview():
        return {"version": __version__, "counts": db.dashboard_counts()}

    @app.get("/v1/hub/timeline")
    def distribution(
        granularity: Literal["day", "week", "month", "year"] = "month",
        basis: Literal[
            "added", "modified", "published", "downloaded", "last_download", "downloads"
        ] = "added",
        tz: str = Query("UTC", max_length=100),
        sid: int | None = None,
        browser: Literal["", "Chrome", "Edge", "Firefox", "Chromium", "PaperHub"] = "",
        period: str | None = Query(None, max_length=12),
        page: int = Query(1, ge=1),
        page_size: int = Query(25, ge=1, le=100),
    ):
        if basis in ("downloaded", "last_download", "downloads"):
            from fastapi import HTTPException

            try:
                return timeline.downloads(db, granularity, basis, period, page, page_size, tz, sid, browser)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        return timeline.timeline(db, granularity, basis, period, page, page_size)

    return app


def main() -> None:
    import uvicorn

    port = int(os.environ.get("PAPERHUB_PORT", "8730"))
    host = os.environ.get("PAPERHUB_HOST", "127.0.0.1")
    app = create_app()
    print(f"PaperHub {__version__}  http://{host}:{port}/", flush=True)
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
