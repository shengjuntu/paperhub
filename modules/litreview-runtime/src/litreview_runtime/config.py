from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping

DEFAULT_CONFIG: dict[str, Any] = {
    "storage": {
        "db_path": "data/litreview.sqlite3",
        "report_dir": "reports",
    },
    "arxiv": {
        "request_delay_sec": 3.0,
        "page_size": 50,
        "max_results_per_category": 50,
        "categories": ["cs.AI", "cs.CL", "cs.LG", "cs.IR"],
        "user_agent": "litreview-runtime/0.2.1 (local research tool; contact: none)",
    },
    "conference": {
        "enabled": True,
        "default_venues": ["iclr", "neurips"],
        "default_year": 2025,
        "accepted_only": False,
        "timeout_sec": 30.0,
        "max_results": 200,
        "user_agent": "litreview-runtime/0.3.4 conference-ingest-lite",
    },
    "llm": {
        "enabled": False,
        "provider": "openai_compatible",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "model": "",
        "temperature": 0.2,
        "max_tokens": 900,
        "timeout_sec": 60.0,
        "use_response_format": True,
        "max_abstract_chars": 4500,
        "fallback_to_rule_score": True,
    },
    "reading_card_llm": {
        "enabled": False,
        "inherit_llm": True,
        "provider": "openai_compatible",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "model": "",
        "temperature": 0.2,
        "max_tokens": 1400,
        "timeout_sec": 60.0,
        "use_response_format": True,
        "max_context_chars": 9000,
        "fallback_to_template": True,
    },

    "core_papers": {
        "agent_memory": [
            {"title": "MemGPT: Towards LLMs as Operating Systems", "aliases": ["MemGPT"], "importance": 0.9, "notes": "Seed for long-term agent memory lineage."},
            {"title": "Generative Agents: Interactive Simulacra of Human Behavior", "aliases": ["Generative Agents"], "importance": 0.85},
            {"title": "Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks", "aliases": ["RAG"], "importance": 0.85},
        ],
        "context_engineering": [
            {"title": "Attention Is All You Need", "importance": 1.0},
        ],
    },
    "profiles": {
        "default": {
            "description": "Agent systems, LLM reasoning, memory, retrieval, ASR, knowledge graphs, and practical AI engineering.",
            "project_context": [
                "Build practical agent runtimes with persistent jobs and tool traces.",
                "Track context engineering, agent memory, retrieval-centered architectures, and paper knowledge graphs.",
                "Use ASR/audio AI papers when they can affect auditory-gateway, speaker services, or forced alignment.",
            ],
            "preferred_categories": {"cs.AI": 0.10, "cs.CL": 0.08, "cs.LG": 0.06, "cs.IR": 0.06},
            "positive_keywords": {
                "agent": 0.12,
                "agents": 0.12,
                "multi-agent": 0.16,
                "agentic": 0.16,
                "reasoning": 0.14,
                "planning": 0.10,
                "world model": 0.18,
                "memory": 0.16,
                "long-term memory": 0.20,
                "context engineering": 0.20,
                "retrieval": 0.14,
                "rag": 0.12,
                "tool use": 0.12,
                "function calling": 0.10,
                "evaluation": 0.08,
                "benchmark": 0.06,
                "knowledge graph": 0.16,
                "ontology": 0.10,
                "information extraction": 0.12,
                "event extraction": 0.10,
                "asr": 0.12,
                "speech": 0.08,
                "speaker": 0.08,
                "diarization": 0.12,
                "alignment": 0.06,
                "forced alignment": 0.14,
            },
            "negative_keywords": {"wireless": 0.20, "traffic": 0.16, "medical imaging": 0.18, "protein": 0.14, "molecule": 0.14},
            "tag_rules": {
                "agent-memory": ["memory", "retrieval", "context"],
                "agent-systems": ["agent", "multi-agent", "tool use", "planning"],
                "reasoning": ["reasoning", "benchmark", "evaluation"],
                "knowledge-graph": ["knowledge graph", "ontology", "information extraction", "event extraction"],
                "speech-asr": ["asr", "speech", "speaker", "diarization", "forced alignment"],
            },
        }
    },
}


def _deep_update(dst: dict[str, Any], src: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in src.items():
        if isinstance(value, Mapping) and isinstance(dst.get(key), dict):
            _deep_update(dst[key], value)
        else:
            dst[key] = value
    return dst


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if path is None:
        return cfg
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"config not found: {p}")
    text = p.read_text(encoding="utf-8")
    if p.suffix.lower() == ".json":
        user_cfg = json.loads(text)
    else:
        try:
            import yaml  # type: ignore
        except ImportError as exc:
            raise RuntimeError("PyYAML is required to load YAML config. Install with: pip install PyYAML") from exc
        user_cfg = yaml.safe_load(text) or {}
    if not isinstance(user_cfg, Mapping):
        raise ValueError(f"config root must be a mapping: {p}")
    return _deep_update(cfg, user_cfg)


def write_default_config(path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        import yaml  # type: ignore

        text = yaml.safe_dump(DEFAULT_CONFIG, allow_unicode=True, sort_keys=False)
    except Exception:
        text = json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2)
    p.write_text(text, encoding="utf-8")
    return p
