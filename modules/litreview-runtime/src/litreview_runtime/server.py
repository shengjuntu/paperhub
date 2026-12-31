import json
import os
from pathlib import Path
from typing import Any

try:
    from fastapi import Request as FastAPIRequest
except Exception:  # pragma: no cover
    FastAPIRequest = Any  # type: ignore

from .config import load_config
from .db import LitReviewDB
from .local_scan import scan_local
from .parse_pipeline import parse_file_to_store
from .ingest.conference.ingest import ingest_conference
from .paths import default_db_path, ensure_default_config, web_static_dir, web_templates_dir
from .reports import render_markdown_report, since_days_iso
from .scoring import score_paper
from .triage import rule_based_triage_result
from .llm_client import LLMError, make_llm_client
from .reading_card import card_to_markdown, generate_reading_card
from .reading_card_llm import draft_reading_card_with_llm

VERSION = "0.3.7"


def _db_from_cfg(config_path: str | None, db_path: str | None) -> LitReviewDB:
    cfg_path = config_path or os.environ.get("LITREVIEW_CONFIG") or str(ensure_default_config())
    cfg = load_config(cfg_path)
    path = db_path or os.environ.get("LITREVIEW_DB") or cfg.get("storage", {}).get("db_path") or str(default_db_path())
    return LitReviewDB(path)


def _rows(db: LitReviewDB, rows: list[Any]) -> list[dict[str, Any]]:
    return [db.paper_to_dict(r) for r in rows]


def _load_runtime_config(config_path: str | None) -> dict[str, Any]:
    cfg_path = config_path or os.environ.get("LITREVIEW_CONFIG") or str(ensure_default_config())
    return load_config(cfg_path)


def _profile_from_config(cfg: dict[str, Any], profile_name: str) -> dict[str, Any]:
    profiles = cfg.get("profiles", {}) or {}
    if profile_name in profiles:
        return dict(profiles[profile_name] or {})
    if "default" in profiles:
        return dict(profiles["default"] or {})
    return {}


def _reading_card_llm_cfg(cfg: dict[str, Any], *, mock: bool = False) -> dict[str, Any]:
    base = dict(cfg.get("llm", {}) or {})
    rcfg = dict(cfg.get("reading_card_llm", {}) or {})
    if rcfg.get("inherit_llm", True):
        merged = {**base, **{k: v for k, v in rcfg.items() if k != "inherit_llm"}}
    else:
        merged = rcfg
    if mock:
        merged["provider"] = "mock"
        merged["model"] = "mock"
        merged["enabled"] = True
    return merged


def _skip_labels(include_ignored: bool = False, extra: list[str] | None = None) -> list[str]:
    labels = [] if include_ignored else ["ignored", "not_relevant"]
    for label in extra or []:
        if label and label not in labels:
            labels.append(label)
    return labels


def create_app(config_path: str | None = None, db_path: str | None = None):
    try:
        from fastapi import Body, FastAPI, HTTPException, Query
        from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
        from fastapi.staticfiles import StaticFiles
        from fastapi.templating import Jinja2Templates
        from pydantic import BaseModel, Field
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("FastAPI server dependencies missing. Install with: pip install 'litreview-runtime[server]'") from exc

    db = _db_from_cfg(config_path, db_path)
    db.init()
    app = FastAPI(title="litreview-runtime", version=VERSION)

    templates = Jinja2Templates(directory=str(web_templates_dir()))
    static_dir = web_static_dir()
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    class SearchPapersRequest(BaseModel):
        query: str | None = None
        source: str | None = None
        mark: str | None = None
        limit: int = Field(default=20, ge=1, le=200)

    class SearchEvidenceRequest(BaseModel):
        query: str
        paper_id: int | None = None
        limit: int = Field(default=10, ge=1, le=100)

    class MarkPaperRequest(BaseModel):
        paper_id: int
        label: str
        note: str | None = None

    class StartJobRequest(BaseModel):
        kind: str
        input: dict[str, Any] = Field(default_factory=dict)

    class ScanRequest(BaseModel):
        root: str
        recursive: bool = True
        hash_files: bool = True
        limit: int | None = Field(default=None, ge=1, le=100000)

    class ParseFileRequest(BaseModel):
        file_id: int
        backend: str = "simple"
        allow_cloud: bool = False
        fallback_simple: bool = True
        fallback_on_low_quality: bool = False
        save_screenshots: bool = False
        ocr_enabled: bool = True
        ocr_language: str = "eng"
        ocr_server_url: str | None = None
        tessdata_path: str | None = None
        max_pages: int | None = Field(default=None, ge=1, le=5000)
        target_pages: str | None = None
        dpi: int = Field(default=150, ge=72, le=600)
        preserve_very_small_text: bool = False
        password: str | None = None
        quiet: bool = True
        num_workers: int = Field(default=4, ge=1, le=64)

    class IngestConferenceRequest(BaseModel):
        venue: str
        year: int = Field(ge=1900, le=2100)
        source: str = "auto"
        jsonl_path: str | None = None
        accepted_only: bool = False
        limit: int | None = Field(default=None, ge=1, le=10000)
        timeout_sec: float = Field(default=30.0, ge=1.0, le=300.0)

    class ScoreRunRequest(BaseModel):
        profile: str = "default"
        rescore: bool = False
        days: int | None = Field(default=None, ge=1, le=3650)
        limit: int = Field(default=200, ge=1, le=10000)
        include_ignored: bool = False
        skip_labels: list[str] = Field(default_factory=list)

    class LocalTriageRunRequest(BaseModel):
        profile: str = "default"
        rescore: bool = False
        days: int | None = Field(default=None, ge=1, le=3650)
        limit: int = Field(default=100, ge=1, le=10000)
        auto_mark: bool = True
        include_ignored: bool = False
        skip_labels: list[str] = Field(default_factory=list)

    class ReadingCardGenerateRequest(BaseModel):
        profile: str = "default"
        max_chunks: int = Field(default=8, ge=0, le=50)
        overwrite: bool = True
        use_llm: bool = False
        mock_llm: bool = False
        fallback_template: bool = True

    class ReadingCardUpdateRequest(BaseModel):
        profile: str = "default"
        status: str = "draft"
        summary: str | None = None
        sections: list[dict[str, Any]] = Field(default_factory=list)
        evidence: list[dict[str, Any]] = Field(default_factory=list)
        notes: str | None = None

    @app.get("/", response_class=HTMLResponse)
    def home(request: FastAPIRequest):
        return templates.TemplateResponse(request=request, name="index.html", context={})

    @app.get("/paper/{paper_id}", response_class=HTMLResponse)
    def paper_page(request: FastAPIRequest, paper_id: int):
        return templates.TemplateResponse(request=request, name="index.html", context={"paper_id": paper_id})

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "db": str(db.path), "version": app.version}

    @app.get("/v1/dashboard")
    def dashboard() -> dict[str, Any]:
        return {"counts": db.dashboard_counts()}

    @app.get("/v1/check-env")
    def check_env() -> dict[str, Any]:
        checks: dict[str, Any] = {
            "version": app.version,
            "db": str(db.path),
            "templates": str(web_templates_dir()),
            "static": str(web_static_dir()),
        }
        for mod in ["fastapi", "uvicorn", "liteparse", "markitdown", "fitz"]:
            try:
                __import__(mod)
                checks[mod] = "ok"
            except Exception as exc:
                checks[mod] = f"missing: {exc.__class__.__name__}"
        try:
            import shutil
            checks["lit_cli"] = shutil.which("lit") or "missing"
            checks["tesseract"] = shutil.which("tesseract") or "missing"
            checks["libreoffice"] = shutil.which("libreoffice") or shutil.which("soffice") or "missing"
        except Exception:
            pass
        return checks

    # Existing v0.2 API -------------------------------------------------
    @app.get("/v1/papers")
    def papers(
        days: int | None = Query(default=None, ge=1, le=3650),
        category: str | None = None,
        source: str | None = None,
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, Any]:
        since = since_days_iso(days) if days else None
        rows = db.list_papers(since=since, source=source, category=category, limit=limit)
        return {"items": _rows(db, rows)}

    @app.get("/v1/papers/{paper_id}")
    def paper_by_id(paper_id: int) -> dict[str, Any]:
        row = db.get_paper_by_id(paper_id)
        if not row:
            raise HTTPException(status_code=404, detail="paper not found")
        d = db.paper_to_dict(row)
        d["files"] = _rows(db, db.list_files(paper_id=paper_id, limit=100))
        d["parse_runs"] = _rows(db, db.list_parse_runs(paper_id=paper_id, limit=20))
        d["chunks"] = _rows(db, db.list_chunks(paper_id=paper_id, limit=20))
        score = db.get_score(paper_id, profile_name="default")
        triage = db.get_latest_triage_result(paper_id, profile_name="default")
        d["score"] = db.paper_to_dict(score) if score else None
        d["triage"] = db.paper_to_dict(triage) if triage else None
        card = db.get_reading_card(paper_id, profile_name="default")
        d["reading_card"] = db.paper_to_dict(card) if card else None
        return d

    def _generate_and_save_reading_card(
        paper_id: int,
        profile: str = "default",
        max_chunks: int = 8,
        overwrite: bool = True,
        use_llm: bool = False,
        mock_llm: bool = False,
        fallback_template: bool = True,
    ) -> dict[str, Any]:
        row = db.get_paper_by_id(paper_id)
        if not row:
            raise HTTPException(status_code=404, detail="paper not found")
        existing = db.get_reading_card(paper_id, profile_name=profile)
        if existing and not overwrite:
            return db.paper_to_dict(existing)
        paper = db.paper_to_dict(row)
        chunks = [db.paper_to_dict(r) for r in db.list_chunks(paper_id=paper_id, limit=max_chunks)]
        score = db.get_score(paper_id, profile_name=profile)
        triage = db.get_latest_triage_result(paper_id, profile_name=profile)
        score_dict = db.paper_to_dict(score) if score else None
        triage_dict = db.paper_to_dict(triage) if triage else None
        existing_notes = db.paper_to_dict(existing).get("notes") if existing else None
        card: dict[str, Any]
        llm_error: str | None = None
        if use_llm:
            try:
                cfg = _load_runtime_config(config_path)
                profile_cfg = _profile_from_config(cfg, profile)
                llm_cfg = _reading_card_llm_cfg(cfg, mock=mock_llm)
                client = make_llm_client(llm_cfg)
                card = draft_reading_card_with_llm(
                    paper,
                    chunks=chunks,
                    score=score_dict,
                    triage=triage_dict,
                    profile_name=profile,
                    profile=profile_cfg,
                    existing_notes=existing_notes,
                    client=client,
                    max_context_chars=int(llm_cfg.get("max_context_chars", 9000)),
                )
            except Exception as exc:
                llm_error = str(exc)
                db.record_agent_event(agent_id=None, tool_name="generate_reading_card_llm", request={"paper_id": paper_id, "profile": profile, "mock_llm": mock_llm}, response=None, status="failed", error_msg=llm_error)
                if not fallback_template:
                    raise HTTPException(status_code=400, detail=llm_error) from exc
                card = generate_reading_card(
                    paper,
                    chunks=chunks,
                    score=score_dict,
                    triage=triage_dict,
                    profile_name=profile,
                    existing_notes=existing_notes,
                )
                card["source"] = "template_fallback"
                note = f"LLM draft failed and template fallback was used: {llm_error}"
                card["notes"] = (str(card.get("notes") or "") + "\n\n" + note).strip()
        else:
            card = generate_reading_card(
                paper,
                chunks=chunks,
                score=score_dict,
                triage=triage_dict,
                profile_name=profile,
                existing_notes=existing_notes,
            )
        card_id = db.upsert_reading_card(
            paper_id=paper_id,
            profile_name=profile,
            status=card.get("status") or "draft",
            source=card.get("source") or "template",
            template_version=card.get("template_version") or "reading-card-v1",
            summary=card.get("summary"),
            sections=card.get("sections") or [],
            evidence=card.get("evidence") or [],
            notes=card.get("notes"),
        )
        saved = db.get_reading_card(paper_id, profile_name=profile)
        out = db.paper_to_dict(saved) if saved else {"id": card_id, **card}
        if llm_error:
            out["llm_error"] = llm_error
        return out

    @app.get("/v1/papers/{paper_id}/reading-card")
    def get_reading_card_api(paper_id: int, profile: str = "default") -> dict[str, Any]:
        row = db.get_reading_card(paper_id, profile_name=profile)
        if not row:
            raise HTTPException(status_code=404, detail="reading card not found")
        return db.paper_to_dict(row)

    @app.post("/v1/papers/{paper_id}/reading-card/generate")
    def generate_reading_card_api(paper_id: int, req: ReadingCardGenerateRequest = Body(...)) -> dict[str, Any]:
        result = _generate_and_save_reading_card(paper_id, profile=req.profile, max_chunks=req.max_chunks, overwrite=req.overwrite, use_llm=req.use_llm, mock_llm=req.mock_llm, fallback_template=req.fallback_template)
        db.record_agent_event(agent_id=None, tool_name="generate_reading_card", request={"paper_id": paper_id, **req.model_dump()}, response={"card_id": result.get("id")}, status="success")
        return result

    @app.put("/v1/papers/{paper_id}/reading-card")
    def update_reading_card_api(paper_id: int, req: ReadingCardUpdateRequest = Body(...)) -> dict[str, Any]:
        if not db.get_paper_by_id(paper_id):
            raise HTTPException(status_code=404, detail="paper not found")
        card_id = db.upsert_reading_card(
            paper_id=paper_id,
            profile_name=req.profile,
            status=req.status,
            source="manual",
            template_version="reading-card-v1",
            summary=req.summary,
            sections=req.sections,
            evidence=req.evidence,
            notes=req.notes,
        )
        row = db.get_reading_card(paper_id, profile_name=req.profile)
        out = db.paper_to_dict(row) if row else {"id": card_id}
        return out

    @app.get("/v1/papers/{paper_id}/reading-card.md", response_model=None)
    def reading_card_markdown_api(paper_id: int, profile: str = "default"):
        paper_row = db.get_paper_by_id(paper_id)
        if not paper_row:
            raise HTTPException(status_code=404, detail="paper not found")
        row = db.get_reading_card(paper_id, profile_name=profile)
        if not row:
            raise HTTPException(status_code=404, detail="reading card not found")
        text = card_to_markdown(db.paper_to_dict(row), db.paper_to_dict(paper_row))
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

    @app.get("/v1/reading-cards")
    def list_reading_cards(profile: str | None = None, limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_reading_cards(profile_name=profile, limit=limit))}

    @app.get("/v1/source-papers/{source_id}")
    def paper_by_source_id(source_id: str, source: str = "arxiv") -> dict[str, Any]:
        row = db.get_paper_by_source_id(source_id, source=source)
        if not row:
            raise HTTPException(status_code=404, detail="paper not found")
        return db.paper_to_dict(row)

    @app.get("/v1/radar")
    def radar(
        profile: str = "default",
        priority: str | None = Query(default=None, pattern="^(high|medium|low)$"),
        days: int = Query(default=1, ge=1, le=3650),
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, Any]:
        rows = db.list_scored_papers(profile_name=profile, priority=priority, since=since_days_iso(days), limit=limit)
        return {"items": _rows(db, rows)}

    @app.get("/v1/triage")
    def triage_results(
        profile: str = "default",
        priority: str | None = Query(default=None, pattern="^(high|medium|low)$"),
        days: int = Query(default=7, ge=1, le=3650),
        limit: int = Query(default=50, ge=1, le=500),
    ) -> dict[str, Any]:
        rows = db.list_llm_triage_results(profile_name=profile, priority=priority, since=since_days_iso(days), limit=limit)
        return {"items": _rows(db, rows)}

    @app.get("/v1/marks")
    def marks(label: str | None = None, days: int | None = Query(default=None, ge=1, le=3650), limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        since = since_days_iso(days) if days else None
        rows = db.list_marks(label=label, since=since, limit=limit)
        return {"items": _rows(db, rows)}

    @app.get("/v1/core-papers")
    def core_papers(topic: str | None = None, limit: int = Query(default=200, ge=1, le=500)) -> dict[str, Any]:
        rows = db.list_core_papers(topic=topic, limit=limit)
        return {"items": _rows(db, rows)}

    @app.get("/v1/reports/radar.md", response_model=None)
    def radar_markdown(profile: str = "default", days: int = Query(default=1, ge=1, le=365), limit: int = Query(default=80, ge=1, le=500)):
        text = render_markdown_report(db, profile_name=profile, days=days, limit=limit)
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

    # Scoring and local triage control ---------------------------------
    @app.get("/v1/scoring/overview")
    def scoring_overview(profile: str = "default") -> dict[str, Any]:
        return {"profile": profile, "counts": db.scoring_overview(profile)}

    @app.post("/v1/scoring/run")
    def scoring_run(req: ScoreRunRequest = Body(...)) -> dict[str, Any]:
        cfg = _load_runtime_config(config_path)
        profile = _profile_from_config(cfg, req.profile)
        since = since_days_iso(req.days) if req.days else None
        skip = _skip_labels(req.include_ignored, req.skip_labels)
        job_id = db.create_job("score_papers", req.model_dump(), status="running")
        try:
            rows = db.unscored_or_all_papers(req.profile, rescore=req.rescore, limit=req.limit, since=since, skip_labels=skip)
            priorities = {"high": 0, "medium": 0, "low": 0}
            scored: list[dict[str, Any]] = []
            for row in rows:
                paper = db.paper_to_dict(row)
                result = score_paper(paper, profile)
                db.save_score(int(row["id"]), req.profile, result)
                priorities[result.priority] = priorities.get(result.priority, 0) + 1
                scored.append({"paper_id": int(row["id"]), "source_id": paper.get("source_id"), "score": result.score, "priority": result.priority})
            out = {"job_id": job_id, "profile": req.profile, "scored_count": len(scored), "priorities": priorities, "items": scored[:50]}
            db.update_job(job_id, status="success", progress=1.0, result=out)
            return out
        except Exception as exc:
            db.update_job(job_id, status="failed", error_msg=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/triage/local-run")
    def local_triage_run(req: LocalTriageRunRequest = Body(...)) -> dict[str, Any]:
        cfg = _load_runtime_config(config_path)
        profile = _profile_from_config(cfg, req.profile)
        since = since_days_iso(req.days) if req.days else None
        skip = _skip_labels(req.include_ignored, req.skip_labels)
        provider = "local_rule"
        model = "deterministic-v1"
        job_id = db.create_job("local_triage", req.model_dump(), status="running")
        run_id = db.begin_triage_run(req.profile, provider, model)
        ok = 0
        failed = 0
        auto_marked = 0
        priorities = {"high": 0, "medium": 0, "low": 0}
        actions: dict[str, int] = {}
        try:
            rows = db.untriaged_or_all_papers(req.profile, provider, model, rescore=req.rescore, limit=req.limit, since=since, skip_labels=skip)
            for row in rows:
                paper = db.paper_to_dict(row)
                try:
                    rule = score_paper(paper, profile)
                    triage = rule_based_triage_result(paper, req.profile, profile, rule)
                    db.save_score(int(row["id"]), req.profile, rule)
                    db.save_llm_triage_result(int(row["id"]), req.profile, provider, model, triage)
                    ok += 1
                    priorities[rule.priority] = priorities.get(rule.priority, 0) + 1
                    actions[triage.suggested_action] = actions.get(triage.suggested_action, 0) + 1
                    if req.auto_mark:
                        label_map = {"deep_read": "deep_read", "read_later": "read_later", "skim": "skimmed", "ignore": "ignored"}
                        label = label_map.get(triage.suggested_action)
                        if label:
                            db.mark_paper_by_id(int(row["id"]), label, note="auto-marked by local rule triage")
                            auto_marked += 1
                except Exception as exc:
                    failed += 1
                    db.save_triage_failure(int(row["id"]), req.profile, provider, model, str(exc))
            status = "success" if failed == 0 else "partial"
            db.finish_triage_run(run_id, status, total_count=len(rows), success_count=ok, failed_count=failed)
            out = {"job_id": job_id, "triage_run_id": run_id, "profile": req.profile, "success_count": ok, "failed_count": failed, "auto_marked": auto_marked, "priorities": priorities, "actions": actions}
            db.update_job(job_id, status=status, progress=1.0, result=out)
            return out
        except Exception as exc:
            db.finish_triage_run(run_id, "failed", total_count=ok + failed, success_count=ok, failed_count=failed, error=str(exc))
            db.update_job(job_id, status="failed", error_msg=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/triage/runs")
    def triage_runs(profile: str | None = None, limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_triage_runs(limit=limit, profile_name=profile))}

    # Local paper store -------------------------------------------------
    @app.get("/v1/files")
    def files(
        paper_id: int | None = None,
        q: str | None = None,
        parse_status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return {"items": _rows(db, db.list_files(paper_id=paper_id, q=q, parse_status=parse_status, limit=limit))}

    @app.get("/v1/files/{file_id}")
    def file_by_id(file_id: int) -> dict[str, Any]:
        row = db.get_file(file_id)
        if not row:
            raise HTTPException(status_code=404, detail="file not found")
        d = db.paper_to_dict(row)
        d["parse_runs"] = _rows(db, db.list_parse_runs(file_id=file_id, limit=20))
        d["chunks"] = _rows(db, db.list_chunks(file_id=file_id, limit=20))
        return d

    @app.get("/v1/files/{file_id}/pdf")
    def open_pdf(file_id: int):
        file = db.get_file(file_id)
        if not file or file["file_type"] != "pdf":
            raise HTTPException(404, "未登记此 PDF")
        path = Path(file["disk_path"])
        if path.suffix.lower() != ".pdf" or not path.is_file():
            raise HTTPException(404, "原 PDF 已移动或不可读，请检查原文件位置或重新扫描目录")
        with path.open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                raise HTTPException(422, "文件缺少 PDF 标识，请核对原件")
        return FileResponse(path, media_type="application/pdf", headers={"Content-Disposition": "inline"})

    @app.get("/v1/files/{file_id}/parse-runs")
    def file_parse_runs(file_id: int, limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_parse_runs(file_id=file_id, limit=limit))}

    @app.get("/v1/files/{file_id}/chunks")
    def file_chunks(file_id: int, limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_chunks(file_id=file_id, limit=limit))}

    @app.get("/v1/papers/{paper_id}/parse-runs")
    def paper_parse_runs(paper_id: int, limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_parse_runs(paper_id=paper_id, limit=limit))}

    @app.get("/v1/papers/{paper_id}/chunks")
    def paper_chunks(paper_id: int, limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_chunks(paper_id=paper_id, limit=limit))}


    def _path_from_parse_run(run_id: int, field: str) -> Path:
        row = db.get_parse_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail="parse run not found")
        value = row[field]
        if not value:
            raise HTTPException(status_code=404, detail=f"parse run has no {field}")
        p = Path(str(value))
        if not p.exists():
            raise HTTPException(status_code=404, detail=f"parse artifact missing: {p}")
        return p

    @app.get("/v1/parse-runs/{run_id}")
    def parse_run(run_id: int) -> dict[str, Any]:
        row = db.get_parse_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail="parse run not found")
        d = db.paper_to_dict(row)
        d["pages"] = _rows(db, db.list_pages(parse_run_id=run_id, limit=20))
        d["chunks"] = _rows(db, db.list_chunks(parse_run_id=run_id, limit=20))
        return d


    @app.get("/v1/parse-runs/{run_id}/diagnostics")
    def parse_run_diagnostics(run_id: int) -> dict[str, Any]:
        row = db.get_parse_run(run_id)
        if not row:
            raise HTTPException(status_code=404, detail="parse run not found")
        d = db.paper_to_dict(row)
        return {
            "id": d.get("id"),
            "backend": d.get("backend"),
            "status": d.get("status"),
            "quality_score": d.get("quality_score"),
            "error_msg": d.get("error_msg"),
            "diagnostics": d.get("diagnostics") or {},
        }

    @app.get("/v1/parse-runs/{run_id}/json")
    def parse_run_json(run_id: int) -> dict[str, Any]:
        p = _path_from_parse_run(run_id, "json_path")
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"cannot read parse JSON: {exc}") from exc

    @app.get("/v1/parse-runs/{run_id}/text", response_model=None)
    def parse_run_text(run_id: int):
        p = _path_from_parse_run(run_id, "text_path")
        return FileResponse(str(p), media_type="text/plain; charset=utf-8", filename=p.name)

    @app.get("/v1/parse-runs/{run_id}/markdown", response_model=None)
    def parse_run_markdown(run_id: int):
        p = _path_from_parse_run(run_id, "markdown_path")
        return FileResponse(str(p), media_type="text/markdown; charset=utf-8", filename=p.name)

    @app.get("/v1/parse-runs/{run_id}/pages")
    def parse_run_pages(run_id: int, limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_pages(parse_run_id=run_id, limit=limit))}

    @app.get("/v1/parse-runs/{run_id}/chunks")
    def parse_run_chunks(run_id: int, limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_chunks(parse_run_id=run_id, limit=limit))}

    @app.get("/v1/pages/{page_id}")
    def page_by_id(page_id: int) -> dict[str, Any]:
        row = db.get_page(page_id)
        if not row:
            raise HTTPException(status_code=404, detail="page not found")
        return db.paper_to_dict(row)

    @app.post("/v1/local/scan")
    def api_scan(req: ScanRequest = Body(...)) -> dict[str, Any]:
        job_id = db.create_job("scan_local", req.model_dump(), status="running")
        try:
            if getattr(app.state,"scan_managed",None):
                result=app.state.scan_managed(req,job_id)
            else:
                result = scan_local(db, Path(req.root), recursive=req.recursive, hash_files=req.hash_files, limit=req.limit)
            db.update_job(job_id, status="success", progress=1.0, result=result)
            return {"job_id": job_id, **result}
        except Exception as exc:
            db.update_job(job_id, status="failed", error_msg=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/local/parse-file")
    def api_parse_file(req: ParseFileRequest = Body(...)) -> dict[str, Any]:
        f = db.get_file(req.file_id)
        if not f:
            raise HTTPException(status_code=404, detail="file not found")
        job_id = db.create_job("parse_file", req.model_dump(), status="running")
        try:
            result = parse_file_to_store(
                db,
                file_id=req.file_id,
                path=Path(str(f["disk_path"])),
                paper_id=f["paper_id"],
                backend_name=req.backend,
                allow_cloud=req.allow_cloud,
                fallback_simple=req.fallback_simple,
                fallback_on_low_quality=req.fallback_on_low_quality,
                save_screenshots=req.save_screenshots,
                ocr_enabled=req.ocr_enabled,
                ocr_language=req.ocr_language,
                ocr_server_url=req.ocr_server_url,
                tessdata_path=req.tessdata_path,
                max_pages=req.max_pages,
                target_pages=req.target_pages,
                dpi=req.dpi,
                preserve_very_small_text=req.preserve_very_small_text,
                password=req.password,
                quiet=req.quiet,
                num_workers=req.num_workers,
            )
            if result.get("status") != "success":
                raise ValueError(result.get("error_msg") or "解析失败，请检查文件或解析器设置")
            db.update_job(job_id, status="success", progress=1.0, result=result)
            return {"job_id": job_id, **result}
        except Exception as exc:
            db.update_job(job_id, status="failed", error_msg=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/ingest/conference")
    def ingest_conference_api(req: IngestConferenceRequest = Body(...)) -> dict[str, Any]:
        job_id = db.create_job("ingest_conf", req.model_dump(), status="running")
        try:
            result = ingest_conference(
                db,
                venue=req.venue,
                year=req.year,
                source=req.source,
                jsonl_path=req.jsonl_path,
                accepted_only=req.accepted_only,
                limit=req.limit,
                timeout_sec=req.timeout_sec,
            )
            db.update_job(job_id, status="success", progress=1.0, result=result)
            return {"job_id": job_id, **result}
        except Exception as exc:
            db.update_job(job_id, status="failed", error_msg=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/ingest/runs")
    def ingest_runs(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_ingest_runs(limit=limit))}

    @app.get("/v1/jobs")
    def jobs(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        return {"items": _rows(db, db.list_jobs(limit=limit))}

    # Agent tool API ----------------------------------------------------
    @app.get("/v1/tools/manifest")
    def tools_manifest() -> dict[str, Any]:
        return {
            "service": app.title,
            "version": app.version,
            "tools": [
                {"name": "search_papers", "method": "POST", "path": "/v1/tools/search_papers", "scopes": ["read:papers"]},
                {"name": "search_evidence", "method": "POST", "path": "/v1/tools/search_evidence", "scopes": ["read:evidence"]},
                {"name": "get_paper", "method": "GET", "path": "/v1/tools/get_paper/{paper_id}", "scopes": ["read:papers"]},
                {"name": "get_page_text", "method": "GET", "path": "/v1/tools/get_page_text/{page_id}", "scopes": ["read:evidence"]},
                {"name": "get_parse_run", "method": "GET", "path": "/v1/parse-runs/{run_id}", "scopes": ["read:evidence"]},
                {"name": "get_parse_run_json", "method": "GET", "path": "/v1/parse-runs/{run_id}/json", "scopes": ["read:evidence"]},
                {"name": "get_parse_run_diagnostics", "method": "GET", "path": "/v1/parse-runs/{run_id}/diagnostics", "scopes": ["read:evidence"]},
                {"name": "get_page_screenshot", "method": "GET", "path": "/v1/tools/get_page_screenshot/{page_id}", "scopes": ["read:evidence"]},
                {"name": "list_files", "method": "GET", "path": "/v1/files", "scopes": ["read:files"]},
                {"name": "ingest_conference", "method": "POST", "path": "/v1/tools/ingest_conference", "scopes": ["run:ingest"]},
                {"name": "score_papers", "method": "POST", "path": "/v1/tools/score_papers", "scopes": ["run:scoring"]},
                {"name": "local_triage", "method": "POST", "path": "/v1/tools/local_triage", "scopes": ["run:triage"]},
                {"name": "get_reading_card", "method": "GET", "path": "/v1/tools/get_reading_card/{paper_id}", "scopes": ["read:notes"]},
                {"name": "generate_reading_card", "method": "POST", "path": "/v1/tools/generate_reading_card/{paper_id}", "scopes": ["write:notes"]},
                {"name": "generate_reading_card_llm", "method": "POST", "path": "/v1/tools/generate_reading_card_llm/{paper_id}", "scopes": ["write:notes", "run:llm"]},
                {"name": "update_reading_card", "method": "PUT", "path": "/v1/papers/{paper_id}/reading-card", "scopes": ["write:notes"]},
                {"name": "mark_paper", "method": "POST", "path": "/v1/tools/mark_paper", "scopes": ["write:marks"]},
                {"name": "start_job", "method": "POST", "path": "/v1/tools/start_job", "scopes": ["run:jobs"]},
                {"name": "get_jobs", "method": "GET", "path": "/v1/jobs", "scopes": ["read:jobs"]},
            ],
        }

    @app.post("/v1/tools/search_papers")
    def tool_search_papers(req: SearchPapersRequest = Body(...)) -> dict[str, Any]:
        try:
            rows = db.search_papers(req.query, source=req.source, mark=req.mark, limit=req.limit)
            out = {"items": _rows(db, rows)}
            db.record_agent_event(agent_id=None, tool_name="search_papers", request=req.model_dump(), response={"count": len(out["items"])}, status="success")
            return out
        except Exception as exc:
            db.record_agent_event(agent_id=None, tool_name="search_papers", request=req.model_dump(), response=None, status="failed", error_msg=str(exc))
            raise

    @app.post("/v1/tools/search_evidence")
    def tool_search_evidence(req: SearchEvidenceRequest = Body(...)) -> dict[str, Any]:
        rows = db.search_chunks(req.query, paper_id=req.paper_id, limit=req.limit)
        out = {"chunks": _rows(db, rows)}
        db.record_agent_event(agent_id=None, tool_name="search_evidence", request=req.model_dump(), response={"count": len(out["chunks"])}, status="success")
        return out

    @app.get("/v1/tools/get_paper/{paper_id}")
    def tool_get_paper(paper_id: int) -> dict[str, Any]:
        return paper_by_id(paper_id)

    @app.get("/v1/tools/get_page_text/{page_id}")
    def tool_get_page_text(page_id: int) -> dict[str, Any]:
        row = db.get_page(page_id)
        if not row:
            raise HTTPException(status_code=404, detail="page not found")
        out = db.paper_to_dict(row)
        db.record_agent_event(agent_id=None, tool_name="get_page_text", request={"page_id": page_id}, response={"chars": len(out.get("text") or "")}, status="success")
        return out


    @app.get("/v1/tools/get_page_screenshot/{page_id}", response_model=None)
    def tool_get_page_screenshot(page_id: int):
        row = db.get_page(page_id)
        if not row:
            raise HTTPException(status_code=404, detail="page not found")
        path = row["screenshot_path"]
        if not path:
            raise HTTPException(status_code=404, detail="page has no screenshot")
        p = Path(str(path))
        if not p.exists():
            raise HTTPException(status_code=404, detail="screenshot file missing")
        db.record_agent_event(agent_id=None, tool_name="get_page_screenshot", request={"page_id": page_id}, response={"path": str(p)}, status="success")
        return FileResponse(str(p), media_type="image/png", filename=p.name)

    @app.get("/v1/tools/get_reading_card/{paper_id}")
    def tool_get_reading_card(paper_id: int, profile: str = "default") -> dict[str, Any]:
        row = db.get_reading_card(paper_id, profile_name=profile)
        if not row:
            raise HTTPException(status_code=404, detail="reading card not found")
        out = db.paper_to_dict(row)
        db.record_agent_event(agent_id=None, tool_name="get_reading_card", request={"paper_id": paper_id, "profile": profile}, response={"card_id": out.get("id")}, status="success")
        return out

    @app.post("/v1/tools/generate_reading_card/{paper_id}")
    def tool_generate_reading_card(paper_id: int, req: ReadingCardGenerateRequest = Body(...)) -> dict[str, Any]:
        result = _generate_and_save_reading_card(paper_id, profile=req.profile, max_chunks=req.max_chunks, overwrite=req.overwrite, use_llm=req.use_llm, mock_llm=req.mock_llm, fallback_template=req.fallback_template)
        db.record_agent_event(agent_id=None, tool_name="generate_reading_card", request={"paper_id": paper_id, **req.model_dump()}, response={"card_id": result.get("id")}, status="success")
        return result

    @app.post("/v1/tools/generate_reading_card_llm/{paper_id}")
    def tool_generate_reading_card_llm(paper_id: int, req: ReadingCardGenerateRequest = Body(...)) -> dict[str, Any]:
        result = _generate_and_save_reading_card(paper_id, profile=req.profile, max_chunks=req.max_chunks, overwrite=req.overwrite, use_llm=True, mock_llm=req.mock_llm, fallback_template=req.fallback_template)
        db.record_agent_event(agent_id=None, tool_name="generate_reading_card_llm", request={"paper_id": paper_id, **req.model_dump()}, response={"card_id": result.get("id"), "source": result.get("source")}, status="success")
        return result

    @app.post("/v1/tools/mark_paper")
    def tool_mark_paper(req: MarkPaperRequest = Body(...)) -> dict[str, Any]:
        row = db.get_paper_by_id(req.paper_id)
        if not row:
            raise HTTPException(status_code=404, detail="paper not found")
        db.mark_paper_by_id(req.paper_id, req.label, note=req.note)
        out = {"status": "ok"}
        db.record_agent_event(agent_id=None, tool_name="mark_paper", request=req.model_dump(), response=out, status="success")
        return out

    @app.post("/v1/tools/ingest_conference")
    def tool_ingest_conference(req: IngestConferenceRequest = Body(...)) -> dict[str, Any]:
        result = ingest_conference_api(req)
        db.record_agent_event(agent_id=None, tool_name="ingest_conference", request=req.model_dump(), response={"inserted": result.get("inserted"), "updated": result.get("updated")}, status="success")
        return result

    @app.post("/v1/tools/score_papers")
    def tool_score_papers(req: ScoreRunRequest = Body(...)) -> dict[str, Any]:
        result = scoring_run(req)
        db.record_agent_event(agent_id=None, tool_name="score_papers", request=req.model_dump(), response={"scored_count": result.get("scored_count")}, status="success")
        return result

    @app.post("/v1/tools/local_triage")
    def tool_local_triage(req: LocalTriageRunRequest = Body(...)) -> dict[str, Any]:
        result = local_triage_run(req)
        db.record_agent_event(agent_id=None, tool_name="local_triage", request=req.model_dump(), response={"success_count": result.get("success_count"), "auto_marked": result.get("auto_marked")}, status="success")
        return result

    @app.post("/v1/tools/start_job")
    def tool_start_job(req: StartJobRequest = Body(...)) -> dict[str, Any]:
        job_id = db.create_job(req.kind, req.input, status="pending")
        out = {"job_id": job_id, "status": "pending"}
        db.record_agent_event(agent_id=None, tool_name="start_job", request=req.model_dump(), response=out, status="success")
        return out

    return app


def main() -> None:
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("uvicorn is missing. Install with: pip install 'litreview-runtime[server]'") from exc

    config_path = os.environ.get("LITREVIEW_CONFIG") or str(ensure_default_config())
    host = os.environ.get("LITREVIEW_HOST", "127.0.0.1")
    port = int(os.environ.get("LITREVIEW_PORT", "8725"))
    app = create_app(config_path=config_path)
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
