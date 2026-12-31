from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .arxiv_client import ArxivClient
from .config import load_config, write_default_config
from .local_scan import scan_local
from .ingest.conference.ingest import ingest_conference
from .parse_pipeline import parse_file_to_store
from .paths import default_db_path, ensure_default_config, web_static_dir, web_templates_dir
from .db import LitReviewDB
from .llm_client import LLMError, make_llm_client
from .reports import render_markdown_report, since_days_iso, write_report
from .scoring import score_paper
from .smoke_pdf import write_tiny_pdf
from .triage import build_triage_messages, triage_paper_with_llm, rule_based_triage_result
from .reading_card import card_to_markdown, generate_reading_card
from .reading_card_llm import draft_reading_card_with_llm

MARK_LABELS = ["favorite", "ignored", "read_later", "deep_read", "core_candidate", "skimmed", "not_relevant"]


def _db_from_cfg(cfg: dict[str, Any], db_path: str | None = None) -> LitReviewDB:
    path = db_path or cfg.get("storage", {}).get("db_path") or str(default_db_path())
    return LitReviewDB(path)


def _profile(cfg: dict[str, Any], name: str) -> dict[str, Any]:
    profiles = cfg.get("profiles", {}) or {}
    if name not in profiles:
        raise KeyError(f"profile not found: {name}. Available: {', '.join(profiles.keys()) or '-'}")
    return profiles[name]


def _llm_cfg_from_args(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    llm_cfg = dict(cfg.get("llm", {}) or {})
    if getattr(args, "mock", False):
        llm_cfg["provider"] = "mock"
        llm_cfg["model"] = "mock"
    for key in ["provider", "base_url", "model"]:
        value = getattr(args, key, None)
        if value:
            llm_cfg[key] = value
    return llm_cfg


def _reading_card_llm_cfg_from_args(cfg: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    base = dict(cfg.get("llm", {}) or {})
    rcfg = dict(cfg.get("reading_card_llm", {}) or {})
    if rcfg.get("inherit_llm", True):
        llm_cfg = {**base, **{k: v for k, v in rcfg.items() if k != "inherit_llm"}}
    else:
        llm_cfg = rcfg
    if getattr(args, "mock", False):
        llm_cfg["provider"] = "mock"
        llm_cfg["model"] = "mock"
        llm_cfg["enabled"] = True
    for key in ["provider", "base_url", "model"]:
        value = getattr(args, key, None)
        if value:
            llm_cfg[key] = value
    return llm_cfg


def _skip_labels_from_args(args: argparse.Namespace) -> list[str]:
    labels = [] if getattr(args, "include_ignored", False) else ["ignored", "not_relevant"]
    extra = getattr(args, "skip_label", None) or []
    for label in extra:
        if label not in labels:
            labels.append(label)
    return labels


def cmd_init(args: argparse.Namespace) -> int:
    cfg_path = write_default_config(args.config)
    cfg = load_config(cfg_path)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    imported = db.import_core_papers(cfg.get("core_papers", {}) or {})
    print(f"config written: {cfg_path}")
    print(f"database ready: {db.path}")
    if imported:
        print(f"core papers imported: {imported}")
    return 0


def cmd_db_init(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    print(f"database ready: {db.path}")
    return 0


def cmd_ingest_arxiv(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    arxiv_cfg = cfg.get("arxiv", {}) or {}
    categories = args.categories or arxiv_cfg.get("categories") or ["cs.AI"]
    if args.query:
        query = args.query
    else:
        query = ArxivClient.category_query(categories)
    max_results = args.max_results or arxiv_cfg.get("max_results_per_category") or 50
    page_size = args.page_size or arxiv_cfg.get("page_size") or 50
    delay = args.delay if args.delay is not None else float(arxiv_cfg.get("request_delay_sec", 3.0))

    client = ArxivClient(user_agent=arxiv_cfg.get("user_agent"))
    run_id = db.begin_ingest_run("arxiv", query)
    inserted = 0
    updated = 0
    try:
        papers = client.paged_search(
            search_query=query,
            max_results=int(max_results),
            page_size=int(page_size),
            delay_sec=float(delay),
            sort_by=args.sort_by,
            sort_order=args.sort_order,
        )
        for p in papers:
            _, is_inserted = db.upsert_paper(p)
            if is_inserted:
                inserted += 1
            else:
                updated += 1
        db.finish_ingest_run(run_id, "success", inserted, updated)
    except Exception as exc:
        db.finish_ingest_run(run_id, "failed", inserted, updated, error=str(exc))
        raise
    print(f"ingested arXiv papers: inserted={inserted} updated={updated} query={query!r}")
    return 0



def cmd_ingest_conf(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    conf_cfg = cfg.get("conference", {}) or {}
    result = ingest_conference(
        db,
        venue=args.venue,
        year=int(args.year),
        source=args.source,
        jsonl_path=args.jsonl,
        accepted_only=args.accepted_only if args.accepted_only is not None else bool(conf_cfg.get("accepted_only", False)),
        limit=args.limit or conf_cfg.get("max_results"),
        timeout_sec=float(args.timeout or conf_cfg.get("timeout_sec", 30.0)),
        user_agent=conf_cfg.get("user_agent"),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

def cmd_score(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    profile = _profile(cfg, args.profile)
    since = since_days_iso(args.days) if args.days else None
    rows = db.unscored_or_all_papers(
        args.profile,
        rescore=args.rescore,
        limit=args.limit,
        since=since,
        skip_labels=_skip_labels_from_args(args),
    )
    count = 0
    for row in rows:
        paper = db.paper_to_dict(row)
        result = score_paper(paper, profile)
        db.save_score(int(row["id"]), args.profile, result)
        count += 1
    print(f"scored papers: {count} profile={args.profile} rescore={args.rescore}")
    return 0


def cmd_local_triage(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    profile = _profile(cfg, args.profile)
    since = since_days_iso(args.days) if args.days else None
    skip_labels = _skip_labels_from_args(args)
    provider = "local_rule"
    model = "deterministic-v1"
    rows = db.untriaged_or_all_papers(
        args.profile,
        provider,
        model,
        rescore=args.rescore,
        limit=args.limit,
        since=since,
        skip_labels=skip_labels,
    )
    if not rows:
        print(f"local triage: success=0 failed=0 profile={args.profile} (no candidate papers)")
        return 0
    run_id = db.begin_triage_run(args.profile, provider, model)
    ok = 0
    failed = 0
    auto_marked = 0
    try:
        for idx, row in enumerate(rows, 1):
            paper = db.paper_to_dict(row)
            try:
                rule = score_paper(paper, profile)
                triage = rule_based_triage_result(paper, args.profile, profile, rule)
                db.save_score(int(row["id"]), args.profile, rule)
                db.save_llm_triage_result(int(row["id"]), args.profile, provider, model, triage)
                ok += 1
                if args.auto_mark:
                    label_map = {"deep_read": "deep_read", "read_later": "read_later", "skim": "skimmed", "ignore": "ignored"}
                    label = label_map.get(triage.suggested_action)
                    if label:
                        db.mark_paper_by_id(int(row["id"]), label, note="auto-marked by local rule triage")
                        auto_marked += 1
                if args.verbose:
                    print(f"[{idx}/{len(rows)}] {paper.get('source_id')} score={rule.score:.3f} priority={rule.priority} action={triage.suggested_action}")
            except Exception as exc:
                failed += 1
                db.save_triage_failure(int(row["id"]), args.profile, provider, model, str(exc))
                print(f"[{idx}/{len(rows)}] failed {paper.get('source_id')}: {exc}", file=sys.stderr)
                if not args.keep_going:
                    raise
        status = "success" if failed == 0 else "partial"
        db.finish_triage_run(run_id, status, total_count=len(rows), success_count=ok, failed_count=failed)
    except Exception as exc:
        db.finish_triage_run(run_id, "failed", total_count=len(rows), success_count=ok, failed_count=failed, error=str(exc))
        raise
    print(f"local triage: success={ok} failed={failed} auto_marked={auto_marked} profile={args.profile}")
    return 0


def cmd_triage(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    profile = _profile(cfg, args.profile)
    llm_cfg = _llm_cfg_from_args(cfg, args)
    provider = str(llm_cfg.get("provider") or "openai_compatible")
    model = str(llm_cfg.get("model") or "") or provider
    max_abstract_chars = int(llm_cfg.get("max_abstract_chars", 4500))
    since = since_days_iso(args.days) if args.days else None
    skip_labels = _skip_labels_from_args(args)

    if args.show_prompt:
        rows = db.untriaged_or_all_papers(
            args.profile,
            provider,
            model,
            rescore=True,
            limit=1,
            since=since,
            skip_labels=skip_labels,
        )
        if not rows:
            print("no papers found")
            return 0
        paper = db.paper_to_dict(rows[0])
        rule = score_paper(paper, profile)
        msgs = build_triage_messages(paper, args.profile, profile, rule, max_abstract_chars=max_abstract_chars)
        for msg in msgs:
            print(f"\n--- {msg.role.upper()} ---\n{msg.content}")
        return 0

    client = make_llm_client(llm_cfg)
    rows = db.untriaged_or_all_papers(
        args.profile,
        provider,
        model,
        rescore=args.rescore,
        limit=args.limit,
        since=since,
        skip_labels=skip_labels,
    )
    if not rows:
        print(f"triaged papers: success=0 failed=0 skipped=0 profile={args.profile} provider={provider} model={model} (no untriaged papers)")
        return 0

    run_id = db.begin_triage_run(args.profile, provider, model)
    ok = 0
    failed = 0
    skipped = 0
    try:
        for idx, row in enumerate(rows, 1):
            paper = db.paper_to_dict(row)
            try:
                rule, merged, llm_result = triage_paper_with_llm(
                    paper,
                    args.profile,
                    profile,
                    client,
                    max_abstract_chars=max_abstract_chars,
                )
                db.save_score(int(row["id"]), args.profile, merged)
                db.save_llm_triage_result(int(row["id"]), args.profile, provider, model, llm_result)
                ok += 1
                if args.auto_mark and llm_result.suggested_action in {"deep_read", "read_later", "skim", "ignore"}:
                    label_map = {"deep_read": "deep_read", "read_later": "read_later", "skim": "skimmed", "ignore": "ignored"}
                    db.mark_paper(str(paper.get("source_id")), label_map[llm_result.suggested_action], note="auto-marked by llm triage")
                if args.verbose:
                    print(f"[{idx}/{len(rows)}] ok {paper.get('source_id')} score={merged.score:.3f} priority={merged.priority} action={llm_result.suggested_action}")
            except Exception as exc:
                failed += 1
                db.save_triage_failure(int(row["id"]), args.profile, provider, model, str(exc))
                if bool(llm_cfg.get("fallback_to_rule_score", True)):
                    rule = score_paper(paper, profile)
                    db.save_score(int(row["id"]), args.profile, rule)
                    skipped += 1
                print(f"[{idx}/{len(rows)}] failed {paper.get('source_id')}: {exc}", file=sys.stderr)
                if not args.keep_going:
                    raise
        status = "success" if failed == 0 else "partial"
        db.finish_triage_run(run_id, status, total_count=len(rows), success_count=ok, failed_count=failed, skipped_count=skipped)
    except Exception as exc:
        db.finish_triage_run(run_id, "failed", total_count=len(rows), success_count=ok, failed_count=failed, skipped_count=skipped, error=str(exc))
        raise
    print(f"triaged papers: success={ok} failed={failed} skipped={skipped} profile={args.profile} provider={provider} model={model}")
    return 0


def _print_rows(db: LitReviewDB, rows: list[Any], scored: bool, llm: bool = False) -> None:
    if not rows:
        print("no papers")
        return
    for idx, r in enumerate(rows, 1):
        d = db.paper_to_dict(r)
        score_part = ""
        if llm:
            score_part = (
                f" llm_score={float(d.get('llm_composite_score', 0.0)):.3f}"
                f" priority={d.get('llm_priority')} action={d.get('suggested_action') or '-'} tags={','.join(d.get('llm_tags') or [])}"
            )
        elif scored:
            score_part = f" score={float(d.get('score', 0.0)):.3f} priority={d.get('priority')} tags={','.join(d.get('tags') or [])}"
        authors = d.get("authors") or []
        authors_text = ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")
        marks = d.get("marks") or []
        mark_text = f" marks={','.join(marks)}" if marks else ""
        print(f"[{idx}] {d.get('source_id')} {d.get('version') or ''}{score_part}{mark_text}")
        print(f"    {d.get('title')}")
        print(f"    {d.get('primary_category') or '-'} | {d.get('published_at') or '-'} | {authors_text}")
        if llm and d.get("one_line_summary"):
            print(f"    summary: {d.get('one_line_summary')}")
        if llm and d.get("llm_reason"):
            print(f"    why: {d.get('llm_reason')}")
        elif d.get("reason"):
            print(f"    why: {d.get('reason')}")
        if d.get("html_url"):
            print(f"    {d.get('html_url')}")


def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    since = since_days_iso(args.days) if args.days else None
    if args.profile:
        rows = db.list_scored_papers(args.profile, priority=args.priority, since=since, limit=args.limit)
        _print_rows(db, rows, scored=True)
    else:
        rows = db.list_papers(since=since, source=args.source, category=args.category, limit=args.limit)
        _print_rows(db, rows, scored=False)
    return 0


def cmd_list_triage(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    since = since_days_iso(args.days) if args.days else None
    rows = db.list_llm_triage_results(
        profile_name=args.profile,
        provider=args.provider,
        model=args.model,
        priority=args.priority,
        suggested_action=args.action,
        tag=args.tag,
        since=since,
        limit=args.limit,
    )
    _print_rows(db, rows, scored=False, llm=True)
    return 0


def cmd_list_failures(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    rows = db.list_triage_failures(args.profile, limit=args.limit)
    if not rows:
        print("no triage failures")
        return 0
    for idx, row in enumerate(rows, 1):
        print(f"[{idx}] {row['source_id']} {row['title']}")
        print(f"    profile={row['profile_name']} provider={row['provider']} model={row['model']} at={row['failure_at']}")
        print(f"    error={row['error']}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    row = db.get_paper_by_source_id(args.source_id, source=args.source)
    if not row:
        print(f"paper not found: {args.source}:{args.source_id}", file=sys.stderr)
        return 2
    d = db.paper_to_dict(row)
    print(json.dumps(d, ensure_ascii=False, indent=2))
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    db.mark_paper(args.source_id, args.label, args.note, source=args.source)
    print(f"marked: {args.source}:{args.source_id} label={args.label}")
    return 0


def cmd_unmark(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    n = db.unmark_paper(args.source_id, args.label, source=args.source)
    print(f"unmarked: {args.source}:{args.source_id} label={args.label} removed={n}")
    return 0


def cmd_list_marks(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    since = since_days_iso(args.days) if args.days else None
    rows = db.list_marks(label=args.label, since=since, limit=args.limit)
    if not rows:
        print("no marked papers")
        return 0
    for idx, row in enumerate(rows, 1):
        d = db.paper_to_dict(row)
        print(f"[{idx}] {d.get('source_id')} mark={d.get('mark_label')} at={d.get('marked_at')}")
        print(f"    {d.get('title')}")
        if d.get("mark_note"):
            print(f"    note: {d.get('mark_note')}")
    return 0


def cmd_core_add(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    core_id = db.add_core_paper(
        title=args.title,
        aliases=args.alias or [],
        topic=args.topic,
        importance=args.importance,
        source=args.source,
        source_id=args.source_id,
        doi=args.doi,
        semantic_scholar_id=args.semantic_scholar_id,
        openalex_id=args.openalex_id,
        notes=args.notes,
    )
    print(f"core paper saved: id={core_id} topic={args.topic or '-'} title={args.title}")
    return 0


def cmd_core_import(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    count = db.import_core_papers(cfg.get("core_papers", {}) or {})
    print(f"core papers imported: {count}")
    return 0


def cmd_core_list(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    rows = db.list_core_papers(topic=args.topic, active_only=not args.all, limit=args.limit)
    if not rows:
        print("no core papers")
        return 0
    for idx, row in enumerate(rows, 1):
        d = db.paper_to_dict(row)
        aliases = d.get("aliases") or []
        print(f"[{idx}] id={d['id']} importance={float(d['importance']):.2f} topic={d.get('topic') or '-'}")
        print(f"    {d.get('title')}")
        if aliases:
            print(f"    aliases: {', '.join(aliases)}")
        ids = []
        for k in ["source_id", "doi", "semantic_scholar_id", "openalex_id"]:
            if d.get(k):
                ids.append(f"{k}={d[k]}")
        if ids:
            print("    " + " | ".join(ids))
        if d.get("notes"):
            print(f"    notes: {d.get('notes')}")
    return 0



def cmd_generate_card(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    paper_id = args.paper_id
    if paper_id is None:
        if not args.source_id:
            raise ValueError("provide --paper-id or --source-id")
        row = db.get_paper_by_source_id(args.source_id, source=args.source)
        if not row:
            raise KeyError(f"paper not found: {args.source}:{args.source_id}")
        paper_id = int(row["id"])
    row = db.get_paper_by_id(int(paper_id))
    if not row:
        raise KeyError(f"paper not found: {paper_id}")
    existing = db.get_reading_card(int(paper_id), profile_name=args.profile)
    if existing and not args.overwrite:
        card = db.paper_to_dict(existing)
    else:
        paper = db.paper_to_dict(row)
        chunks = [db.paper_to_dict(r) for r in db.list_chunks(paper_id=int(paper_id), limit=args.max_chunks)]
        score = db.get_score(int(paper_id), profile_name=args.profile)
        triage = db.get_latest_triage_result(int(paper_id), profile_name=args.profile)
        score_dict = db.paper_to_dict(score) if score else None
        triage_dict = db.paper_to_dict(triage) if triage else None
        existing_notes = db.paper_to_dict(existing).get("notes") if existing else None
        if args.llm:
            try:
                llm_cfg = _reading_card_llm_cfg_from_args(cfg, args)
                client = make_llm_client(llm_cfg)
                card = draft_reading_card_with_llm(
                    paper,
                    chunks=chunks,
                    score=score_dict,
                    triage=triage_dict,
                    profile_name=args.profile,
                    profile=_profile(cfg, args.profile),
                    existing_notes=existing_notes,
                    client=client,
                    max_context_chars=int(llm_cfg.get("max_context_chars", 9000)),
                )
            except Exception as exc:
                if args.no_fallback:
                    raise
                print(f"warning: LLM reading-card draft failed, using template fallback: {exc}", file=sys.stderr)
                card = generate_reading_card(
                    paper,
                    chunks=chunks,
                    score=score_dict,
                    triage=triage_dict,
                    profile_name=args.profile,
                    existing_notes=existing_notes,
                )
                card["source"] = "template_fallback"
                card["notes"] = (str(card.get("notes") or "") + f"\n\nLLM draft failed and template fallback was used: {exc}").strip()
        else:
            card = generate_reading_card(
                paper,
                chunks=chunks,
                score=score_dict,
                triage=triage_dict,
                profile_name=args.profile,
                existing_notes=existing_notes,
            )
        db.upsert_reading_card(
            paper_id=int(paper_id),
            profile_name=args.profile,
            status=card.get("status") or "draft",
            source=card.get("source") or "template",
            template_version=card.get("template_version") or "reading-card-v1",
            summary=card.get("summary"),
            sections=card.get("sections") or [],
            evidence=card.get("evidence") or [],
            notes=card.get("notes"),
        )
        card = db.paper_to_dict(db.get_reading_card(int(paper_id), profile_name=args.profile))
    if args.markdown:
        print(card_to_markdown(card, db.paper_to_dict(row)))
    else:
        print(json.dumps(card, ensure_ascii=False, indent=2))
    return 0

def cmd_show_card(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    row = db.get_reading_card(args.paper_id, profile_name=args.profile)
    if not row:
        raise KeyError(f"reading card not found: paper_id={args.paper_id} profile={args.profile}")
    card = db.paper_to_dict(row)
    paper = db.paper_to_dict(db.get_paper_by_id(args.paper_id)) if db.get_paper_by_id(args.paper_id) else {}
    if args.markdown:
        print(card_to_markdown(card, paper))
    else:
        print(json.dumps(card, ensure_ascii=False, indent=2))
    return 0

def cmd_report(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    text = render_markdown_report(db, profile_name=args.profile, days=args.days, limit=args.limit)
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    else:
        report_dir = cfg.get("storage", {}).get("report_dir") or "reports"
        path = write_report(text, report_dir)
    print(f"report written: {path}")
    return 0


def cmd_daily(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    arxiv_cfg = cfg.get("arxiv", {}) or {}
    ingest_args = argparse.Namespace(
        config=args.config,
        db=args.db,
        categories=args.categories or arxiv_cfg.get("categories") or ["cs.AI"],
        query=args.query,
        max_results=args.max_results or arxiv_cfg.get("max_results_per_category") or 50,
        page_size=args.page_size or arxiv_cfg.get("page_size") or 50,
        delay=args.delay,
        sort_by="submittedDate",
        sort_order="descending",
    )
    cmd_ingest_arxiv(ingest_args)
    llm_enabled = bool((cfg.get("llm", {}) or {}).get("enabled", False)) or args.llm or args.mock
    if llm_enabled:
        triage_args = argparse.Namespace(
            config=args.config,
            db=args.db,
            profile=args.profile,
            rescore=args.rescore,
            limit=args.triage_limit or 100,
            provider=args.provider,
            base_url=args.base_url,
            model=args.model,
            mock=args.mock,
            keep_going=True,
            verbose=args.verbose,
            show_prompt=False,
            days=args.days if args.only_new else None,
            include_ignored=args.include_ignored,
            skip_label=args.skip_label,
            auto_mark=args.auto_mark,
        )
        cmd_triage(triage_args)
    else:
        score_args = argparse.Namespace(
            config=args.config,
            db=args.db,
            profile=args.profile,
            rescore=args.rescore,
            limit=5000,
            days=args.days if args.only_new else None,
            include_ignored=args.include_ignored,
            skip_label=args.skip_label,
        )
        cmd_score(score_args)
    report_args = argparse.Namespace(config=args.config, db=args.db, profile=args.profile, days=args.days, limit=args.limit, output=args.output)
    cmd_report(report_args)
    return 0



def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn
    from .server import create_app

    app = create_app(config_path=args.config, db_path=args.db)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def cmd_check_env(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else ensure_default_config()
    cfg = load_config(str(cfg_path))
    db = _db_from_cfg(cfg, args.db)
    db.init()
    print("LitReview Runtime Environment Check")
    print(f"config: {cfg_path}")
    print(f"database: {db.path}")
    print(f"templates: {web_templates_dir()} {'OK' if web_templates_dir().exists() else 'MISSING'}")
    print(f"static: {web_static_dir()} {'OK' if web_static_dir().exists() else 'MISSING'}")
    for mod in ["fastapi", "uvicorn", "liteparse", "markitdown", "fitz"]:
        try:
            __import__(mod)
            status = "OK"
        except Exception as exc:
            status = f"missing ({exc.__class__.__name__})"
        print(f"{mod}: {status}")
    try:
        import shutil
        print(f"lit cli: {shutil.which('lit') or 'missing'}")
        print(f"tesseract: {shutil.which('tesseract') or 'missing'}")
        print(f"libreoffice: {shutil.which('libreoffice') or shutil.which('soffice') or 'missing'}")
    except Exception:
        pass
    return 0


def cmd_scan_local(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    result = scan_local(db, Path(args.root), recursive=args.recursive, hash_files=not args.no_hash, limit=args.limit)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_parse_file(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    rows = [dict(r) for r in db.list_files(limit=100000) if int(r["id"]) == int(args.file_id)]
    if not rows:
        raise KeyError(f"file not found: {args.file_id}")
    row = rows[0]
    result = parse_file_to_store(
        db,
        file_id=int(args.file_id),
        path=Path(str(row["path"])),
        paper_id=row.get("paper_id"),
        backend_name=args.backend,
        allow_cloud=args.allow_cloud,
        fallback_simple=not args.no_fallback_simple,
        fallback_on_low_quality=args.fallback_on_low_quality,
        save_screenshots=args.save_screenshots,
        ocr_enabled=not args.no_ocr,
        ocr_language=args.ocr_language,
        ocr_server_url=args.ocr_server_url,
        tessdata_path=args.tessdata_path,
        max_pages=args.max_pages,
        target_pages=args.target_pages,
        dpi=args.dpi,
        preserve_very_small_text=args.preserve_very_small_text,
        password=args.password,
        quiet=not args.verbose_parser,
        num_workers=args.num_workers,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0



def cmd_show_parse_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    db = _db_from_cfg(cfg, args.db)
    db.init()
    row = db.get_parse_run(args.run_id)
    if not row:
        raise KeyError(f"parse run not found: {args.run_id}")
    d = db.paper_to_dict(row)
    if args.include_pages:
        d["pages"] = [db.paper_to_dict(r) for r in db.list_pages(parse_run_id=args.run_id, limit=args.page_limit)]
    if args.include_chunks:
        d["chunks"] = [db.paper_to_dict(r) for r in db.list_chunks(parse_run_id=args.run_id, limit=args.chunk_limit)]
    print(json.dumps(d, ensure_ascii=False, indent=2))
    return 0


def cmd_smoke_local(args: argparse.Namespace) -> int:
    """End-to-end smoke test designed for packaged executables.

    It avoids network access, creates a tiny uncompressed PDF, scans it, parses it,
    verifies chunk search, and prints a JSON summary. Use this first when a bundled
    exe behaves differently from source mode.
    """
    workdir = Path(args.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = Path(args.db).resolve() if args.db else workdir / "smoke.sqlite3"
    docs_dir = workdir / "docs"
    pdf_path = write_tiny_pdf(docs_dir / "2606.00001-litreview-smoke.pdf")
    db = LitReviewDB(db_path)
    db.init()
    scan = scan_local(db, docs_dir, recursive=True, hash_files=not args.no_hash, limit=10)
    files = db.list_files(q="2606.00001", limit=10)
    if not files:
        raise RuntimeError("smoke scan did not register the generated PDF")
    f = files[0]
    parse = parse_file_to_store(
        db,
        file_id=int(f["id"]),
        path=Path(str(f["path"])),
        paper_id=f["paper_id"],
        backend_name=args.backend,
        fallback_simple=True,
        fallback_on_low_quality=False,
        save_screenshots=args.save_screenshots,
        ocr_enabled=not args.no_ocr,
        max_pages=args.max_pages,
    )
    hits = db.search_chunks("packaged executable", paper_id=int(f["paper_id"]), limit=5)
    if parse.get("status") != "success":
        raise RuntimeError(f"smoke parse failed: {parse}")
    if not hits:
        raise RuntimeError("smoke parse produced no searchable evidence for expected query")
    summary = {
        "status": "ok",
        "workdir": str(workdir),
        "db": str(db_path),
        "pdf": str(pdf_path),
        "scan": scan,
        "parse": parse,
        "search_hits": len(hits),
        "first_hit": db.paper_to_dict(hits[0]),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="litreview", description="Daily arXiv Radar runtime")
    p.add_argument("--config", default="config/config.example.yaml", help="Path to YAML/JSON config")
    p.add_argument("--db", default=None, help="Override SQLite db path")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("serve", help="Run Web UI and REST/Agent API")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8725)
    sp.add_argument("--db", default=None)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("check-env", help="Check packager/resource/parser environment")
    sp.add_argument("--db", default=None)
    sp.set_defaults(func=cmd_check_env)

    sp = sub.add_parser("scan-local", help="Scan local folders into the paper store")
    sp.add_argument("root")
    sp.add_argument("--db", default=None)
    sp.add_argument("--recursive", action="store_true", default=True)
    sp.add_argument("--no-hash", action="store_true")
    sp.add_argument("--limit", type=int)
    sp.set_defaults(func=cmd_scan_local)

    sp = sub.add_parser("parse-file", help="Parse one local file and build evidence chunks")
    sp.add_argument("file_id", type=int)
    sp.add_argument("--db", default=None)
    sp.add_argument("--backend", default="liteparse", choices=["liteparse", "markitdown", "llamaparse", "simple"])
    sp.add_argument("--allow-cloud", action="store_true")
    sp.add_argument("--no-fallback-simple", action="store_true", help="Do not fallback to the simple/PyMuPDF parser when the requested backend fails")
    sp.add_argument("--fallback-on-low-quality", action="store_true", help="Fallback to simple parser when quality score is low")
    sp.add_argument("--save-screenshots", action="store_true", help="Ask parser to save page screenshots when supported")
    sp.add_argument("--no-ocr", action="store_true", help="Disable LiteParse OCR for faster native-text PDF parsing")
    sp.add_argument("--ocr-language", default="eng")
    sp.add_argument("--ocr-server-url")
    sp.add_argument("--tessdata-path")
    sp.add_argument("--max-pages", type=int)
    sp.add_argument("--target-pages", help="LiteParse target pages, e.g. 1-5,10")
    sp.add_argument("--dpi", type=int, default=150)
    sp.add_argument("--preserve-very-small-text", action="store_true")
    sp.add_argument("--password")
    sp.add_argument("--num-workers", type=int, default=4)
    sp.add_argument("--verbose-parser", action="store_true")
    sp.set_defaults(func=cmd_parse_file)


    sp = sub.add_parser("show-parse-run", help="Show a parse run, diagnostics, and optional pages/chunks as JSON")
    sp.add_argument("run_id", type=int)
    sp.add_argument("--db", default=None)
    sp.add_argument("--include-pages", action="store_true")
    sp.add_argument("--include-chunks", action="store_true")
    sp.add_argument("--page-limit", type=int, default=20)
    sp.add_argument("--chunk-limit", type=int, default=20)
    sp.set_defaults(func=cmd_show_parse_run)

    sp = sub.add_parser("smoke-local", help="Create a tiny PDF and run scan -> parse -> evidence search for packaged builds")
    sp.add_argument("--workdir", default="runtime/smoke")
    sp.add_argument("--db", default=None)
    sp.add_argument("--backend", default="simple", choices=["simple", "liteparse"])
    sp.add_argument("--no-hash", action="store_true")
    sp.add_argument("--no-ocr", action="store_true")
    sp.add_argument("--save-screenshots", action="store_true")
    sp.add_argument("--max-pages", type=int, default=2)
    sp.set_defaults(func=cmd_smoke_local)

    sp = sub.add_parser("init", help="Write default config and initialize database")
    sp.add_argument("--config", default="config/config.example.yaml")
    sp.add_argument("--db", default=None)
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("db-init", help="Initialize database tables")
    sp.add_argument("--db", default=None)
    sp.set_defaults(func=cmd_db_init)

    sp = sub.add_parser("ingest-arxiv", help="Ingest papers from the arXiv API")
    sp.add_argument("--categories", nargs="+", help="arXiv categories, e.g. cs.AI cs.CL cs.LG")
    sp.add_argument("--query", help="Raw arXiv API search_query. Overrides categories.")
    sp.add_argument("--max-results", type=int)
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--delay", type=float, default=None, help="Delay between arXiv requests; default from config")
    sp.add_argument("--sort-by", default="submittedDate", choices=["relevance", "lastUpdatedDate", "submittedDate"])
    sp.add_argument("--sort-order", default="descending", choices=["ascending", "descending"])
    sp.set_defaults(func=cmd_ingest_arxiv)


    sp = sub.add_parser("ingest-conf", help="Ingest conference papers into the unified paper table")
    sp.add_argument("--venue", required=True, help="Conference venue, e.g. iclr or neurips")
    sp.add_argument("--year", type=int, required=True)
    sp.add_argument("--source", default="auto", choices=["auto", "openreview", "jsonl"], help="auto/openreview for ICLR/NeurIPS, jsonl for local imported records")
    sp.add_argument("--jsonl", help="Local JSONL file for offline/import tests")
    sp.add_argument("--accepted-only", action="store_true", default=None)
    sp.add_argument("--limit", type=int)
    sp.add_argument("--timeout", type=float)
    sp.set_defaults(func=cmd_ingest_conf)

    sp = sub.add_parser("score", help="Score unscored papers with transparent rules")
    sp.add_argument("--profile", default="default")
    sp.add_argument("--rescore", action="store_true")
    sp.add_argument("--limit", type=int, default=1000)
    sp.add_argument("--days", type=int, default=None, help="Only score papers published in the last N days")
    sp.add_argument("--include-ignored", action="store_true", help="Do not skip papers marked ignored/not_relevant")
    sp.add_argument("--skip-label", action="append", default=[], help="Extra mark label to skip; can repeat")
    sp.set_defaults(func=cmd_score)

    sp = sub.add_parser("local-triage", help="Run deterministic local triage from transparent rule scoring")
    sp.add_argument("--profile", default="default")
    sp.add_argument("--rescore", action="store_true")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--days", type=int, default=None, help="Only triage papers published in the last N days")
    sp.add_argument("--include-ignored", action="store_true", help="Do not skip papers marked ignored/not_relevant")
    sp.add_argument("--skip-label", action="append", default=[], help="Extra mark label to skip; can repeat")
    sp.add_argument("--auto-mark", action="store_true", help="Mark papers based on suggested_action")
    sp.add_argument("--keep-going", action="store_true")
    sp.add_argument("--verbose", action="store_true")
    sp.set_defaults(func=cmd_local_triage)

    sp = sub.add_parser("triage", help="Run LLM triage agent and save enriched paper scores")
    sp.add_argument("--profile", default="default")
    sp.add_argument("--rescore", action="store_true", help="Force LLM call even when a cached result exists")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--days", type=int, default=None, help="Only triage papers published in the last N days")
    sp.add_argument("--provider", help="Override llm.provider, e.g. openai_compatible or mock")
    sp.add_argument("--base-url", help="Override llm.base_url")
    sp.add_argument("--model", help="Override llm.model")
    sp.add_argument("--mock", action="store_true", help="Use deterministic local mock LLM for offline tests")
    sp.add_argument("--keep-going", action="store_true", help="Continue when one paper fails")
    sp.add_argument("--verbose", action="store_true")
    sp.add_argument("--show-prompt", action="store_true", help="Print one generated prompt and exit")
    sp.add_argument("--include-ignored", action="store_true", help="Do not skip papers marked ignored/not_relevant")
    sp.add_argument("--skip-label", action="append", default=[], help="Extra mark label to skip; can repeat")
    sp.add_argument("--auto-mark", action="store_true", help="Mark papers based on LLM suggested_action")
    sp.set_defaults(func=cmd_triage)

    sp = sub.add_parser("list", help="List papers")
    sp.add_argument("--profile", help="If set, list scored papers for this profile")
    sp.add_argument("--priority", choices=["high", "medium", "low"])
    sp.add_argument("--days", type=int, default=None)
    sp.add_argument("--source", default="arxiv")
    sp.add_argument("--category")
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("list-triage", help="List detailed cached LLM triage results")
    sp.add_argument("--profile", default="default")
    sp.add_argument("--provider")
    sp.add_argument("--model")
    sp.add_argument("--priority", choices=["high", "medium", "low"])
    sp.add_argument("--action", choices=["deep_read", "read_later", "skim", "ignore"])
    sp.add_argument("--tag")
    sp.add_argument("--days", type=int, default=None)
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(func=cmd_list_triage)

    sp = sub.add_parser("list-failures", help="List recent LLM triage failures")
    sp.add_argument("--profile")
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(func=cmd_list_failures)

    sp = sub.add_parser("show", help="Show one paper as JSON")
    sp.add_argument("source_id", help="arXiv id without version, e.g. 2605.04897")
    sp.add_argument("--source", default="arxiv")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("mark", help="Mark a paper")
    sp.add_argument("source_id")
    sp.add_argument("--source", default="arxiv")
    sp.add_argument("--label", required=True, choices=MARK_LABELS)
    sp.add_argument("--note")
    sp.set_defaults(func=cmd_mark)

    sp = sub.add_parser("unmark", help="Remove a paper mark")
    sp.add_argument("source_id")
    sp.add_argument("--source", default="arxiv")
    sp.add_argument("--label", required=True, choices=MARK_LABELS)
    sp.set_defaults(func=cmd_unmark)

    sp = sub.add_parser("list-marks", help="List marked papers")
    sp.add_argument("--label", choices=MARK_LABELS)
    sp.add_argument("--days", type=int)
    sp.add_argument("--limit", type=int, default=100)
    sp.set_defaults(func=cmd_list_marks)

    sp = sub.add_parser("core-add", help="Manually add a core paper seed for future reference-tree scoring")
    sp.add_argument("--title", required=True)
    sp.add_argument("--alias", action="append", default=[])
    sp.add_argument("--topic")
    sp.add_argument("--importance", type=float, default=0.7)
    sp.add_argument("--source")
    sp.add_argument("--source-id")
    sp.add_argument("--doi")
    sp.add_argument("--semantic-scholar-id")
    sp.add_argument("--openalex-id")
    sp.add_argument("--notes")
    sp.set_defaults(func=cmd_core_add)

    sp = sub.add_parser("core-import", help="Import core_papers from config")
    sp.set_defaults(func=cmd_core_import)

    sp = sub.add_parser("core-list", help="List core paper seeds")
    sp.add_argument("--topic")
    sp.add_argument("--all", action="store_true", help="Show inactive records too")
    sp.add_argument("--limit", type=int, default=200)
    sp.set_defaults(func=cmd_core_list)

    sp = sub.add_parser("generate-card", help="Generate or refresh an editable reading card for one paper")
    sp.add_argument("--paper-id", type=int)
    sp.add_argument("--source-id", help="Use source id when paper id is unknown")
    sp.add_argument("--source", default="arxiv")
    sp.add_argument("--profile", default="default")
    sp.add_argument("--max-chunks", type=int, default=8)
    sp.add_argument("--overwrite", action="store_true", default=True)
    sp.add_argument("--no-overwrite", dest="overwrite", action="store_false")
    sp.add_argument("--llm", action="store_true", help="Use reading_card_llm/openai-compatible draft generation")
    sp.add_argument("--mock", action="store_true", help="Use deterministic mock LLM for offline tests")
    sp.add_argument("--no-fallback", action="store_true", help="Fail instead of falling back to deterministic template when LLM draft fails")
    sp.add_argument("--provider")
    sp.add_argument("--base-url")
    sp.add_argument("--model")
    sp.add_argument("--markdown", action="store_true")
    sp.set_defaults(func=cmd_generate_card)

    sp = sub.add_parser("show-card", help="Show a saved reading card")
    sp.add_argument("paper_id", type=int)
    sp.add_argument("--profile", default="default")
    sp.add_argument("--markdown", action="store_true")
    sp.set_defaults(func=cmd_show_card)

    sp = sub.add_parser("report", help="Generate Markdown radar report")
    sp.add_argument("--profile", default="default")
    sp.add_argument("--days", type=int, default=1)
    sp.add_argument("--limit", type=int, default=80)
    sp.add_argument("--output")
    sp.set_defaults(func=cmd_report)

    sp = sub.add_parser("daily", help="One-command ingest -> score/triage -> Markdown report")
    sp.add_argument("--categories", nargs="+")
    sp.add_argument("--query")
    sp.add_argument("--max-results", type=int)
    sp.add_argument("--page-size", type=int)
    sp.add_argument("--delay", type=float, default=None)
    sp.add_argument("--profile", default="default")
    sp.add_argument("--rescore", action="store_true")
    sp.add_argument("--days", type=int, default=1)
    sp.add_argument("--only-new", action="store_true", help="Score/triage only papers published in the report window")
    sp.add_argument("--limit", type=int, default=80)
    sp.add_argument("--output")
    sp.add_argument("--llm", action="store_true", help="Run LLM triage after ingest")
    sp.add_argument("--triage-limit", type=int, default=100, help="Max papers sent to LLM during daily run")
    sp.add_argument("--provider")
    sp.add_argument("--base-url")
    sp.add_argument("--model")
    sp.add_argument("--mock", action="store_true")
    sp.add_argument("--verbose", action="store_true")
    sp.add_argument("--include-ignored", action="store_true", help="Do not skip papers marked ignored/not_relevant")
    sp.add_argument("--skip-label", action="append", default=[], help="Extra mark label to skip; can repeat")
    sp.add_argument("--auto-mark", action="store_true", help="Mark papers based on LLM suggested_action")
    sp.set_defaults(func=cmd_daily)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except LLMError as exc:
        print(f"llm error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
