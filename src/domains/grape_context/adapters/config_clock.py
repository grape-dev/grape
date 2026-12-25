from __future__ import annotations

import copy
import json
import os
import time
from typing import Any

from src.domains.grape_context.domain.models import SourceBinding, TargetConfig

_DEFAULTS: dict[str, Any] = {
    "min_regeneration_interval": 60,
    "aggregate_interval_seconds": 86400,
    "governance_interval_seconds": 3600,
    "evolution_interval_seconds": 3600,
    "retry_backoff_base": 30,
    "retry_backoff_cap": 3600,
    "publish_backoff_base": 60,
    "publish_backoff_cap": 3600,
    "lock_ttl": 120,
    "claim_lease_seconds": 900,
    "scan_time_limit_seconds": 300,
    "per_target_scan_limit": 50,
    "list_ready_limit": 50,
    "webhook_max_attempts": 5,
    "webhook_retention_seconds": 604800,
    "asset_max_images": 8,
    "asset_timeout_seconds": 20,
    "asset_max_bytes": 10 * 1024 * 1024,
    "published_fetch_concurrency": 4,
    "git_timeout_seconds": 300,
    "extractor_backend": "llm",
    "llm": {
        "base_url": "",
        "model": "",
        "api_key_env": "GRAPE_CONTEXT_LLM_API_KEY",
        "timeout": 120,
        "max_images": 8,
    },
    "worker": {
        "agent_session_id": "",
        "runtime_id": 0,
        "pool_agent_type": "",
        "agent_type": "issue",
        "repo_key": "",
        "issue_id": "",
        "cwd": "",
        "timeout_seconds": 600,
        "poll_interval": 2,
    },
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except ValueError:
        return default


class ConfigClockAdapter:
    def __init__(self, path: str | None = None):
        self.path = path

    def _settings_path(self) -> str:
        if self.path:
            return self.path
        from src.kernel.config import CONFIG_DIR

        return os.path.join(CONFIG_DIR, "grape-context.json")

    def settings(self) -> dict[str, Any]:
        file_cfg: dict[str, Any] = {}
        path = self._settings_path()
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    data = json.load(handle)
                if isinstance(data, dict):
                    file_cfg = data
            except Exception:
                file_cfg = {}
        cfg = _merge(_DEFAULTS, file_cfg)
        cfg["min_regeneration_interval"] = _env_float(
            "GRAPE_CONTEXT_MIN_REGENERATION_INTERVAL",
            float(cfg["min_regeneration_interval"]))
        cfg["aggregate_interval_seconds"] = _env_float(
            "GRAPE_CONTEXT_AGGREGATE_INTERVAL_SECONDS",
            float(cfg["aggregate_interval_seconds"]))
        cfg["governance_interval_seconds"] = _env_float(
            "GRAPE_CONTEXT_GOVERNANCE_INTERVAL_SECONDS",
            float(cfg["governance_interval_seconds"]))
        cfg["evolution_interval_seconds"] = _env_float(
            "GRAPE_CONTEXT_EVOLUTION_INTERVAL_SECONDS",
            float(cfg["evolution_interval_seconds"]))
        cfg["lock_ttl"] = int(_env_float("GRAPE_CONTEXT_LOCK_TTL",
                                         float(cfg["lock_ttl"])))
        cfg["scan_time_limit_seconds"] = _env_float(
            "GRAPE_CONTEXT_SCAN_TIME_LIMIT_SECONDS",
            float(cfg["scan_time_limit_seconds"]))
        backend = os.environ.get("GRAPE_CONTEXT_EXTRACTOR_BACKEND")
        if backend:
            cfg["extractor_backend"] = backend
        llm = cfg.setdefault("llm", {})
        for env_name, key in (
            ("GRAPE_CONTEXT_LLM_BASE_URL", "base_url"),
            ("GRAPE_CONTEXT_LLM_MODEL", "model"),
            ("GRAPE_CONTEXT_LLM_API_KEY_ENV", "api_key_env"),
        ):
            value = os.environ.get(env_name)
            if value:
                llm[key] = value
        worker = cfg.setdefault("worker", {})
        for env_name, key in (
            ("GRAPE_CONTEXT_WORKER_AGENT_SESSION_ID", "agent_session_id"),
            ("GRAPE_CONTEXT_WORKER_POOL_AGENT_TYPE", "pool_agent_type"),
            ("GRAPE_CONTEXT_WORKER_AGENT_TYPE", "agent_type"),
            ("GRAPE_CONTEXT_WORKER_REPO_KEY", "repo_key"),
            ("GRAPE_CONTEXT_WORKER_ISSUE_ID", "issue_id"),
            ("GRAPE_CONTEXT_WORKER_CWD", "cwd"),
        ):
            value = os.environ.get(env_name)
            if value:
                worker[key] = value
        try:
            worker_timeout = float(worker.get("timeout_seconds") or 0)
            llm_timeout = float(llm.get("timeout") or 0)
            asset_timeout = float(cfg.get("asset_timeout_seconds") or 0)
            asset_limit = int(cfg.get("asset_max_images") or 0)
            extraction_budget = max(worker_timeout, llm_timeout + asset_timeout * asset_limit)
            lease_floor = extraction_budget * 1.5
            cfg["claim_lease_seconds"] = max(
                float(cfg.get("claim_lease_seconds") or 0), lease_floor)
        except (TypeError, ValueError):
            pass
        return cfg

    def _to_target(self, row: dict[str, Any]) -> TargetConfig:
        try:
            raw_sources = json.loads(row.get("sources_json") or "[]")
        except Exception:
            raw_sources = []
        sources = [SourceBinding.from_dict(s) for s in raw_sources
                   if isinstance(s, dict)]
        return TargetConfig(
            target_key=str(row.get("target_key") or ""),
            enabled=bool(row.get("enabled")),
            sources=sources,
            base_branch=str(row.get("base_branch") or ""),
            publish_state=str(row.get("publish_state") or ""),
            publish_attempts=int(row.get("publish_attempts") or 0),
            publish_next_retry_at=float(row.get("publish_next_retry_at") or 0),
            last_error=str(row.get("last_error") or ""),
        )

    def load(self, target_key: str) -> TargetConfig | None:
        from src.domains.mgmt.public import grape_context_target_get

        row = grape_context_target_get(target_key)
        return self._to_target(row) if row else None

    def list_targets(self) -> list[TargetConfig]:
        from src.domains.mgmt.public import grape_context_target_list

        return [self._to_target(r) for r in grape_context_target_list()]

    def save_target(self, target_key: str, enabled: bool,
                    sources: list[SourceBinding],
                    base_branch: str = "") -> TargetConfig:
        from src.domains.mgmt.public import grape_context_target_upsert

        payload = [s.to_dict() for s in sources]
        row = grape_context_target_upsert(
            target_key, bool(enabled),
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            base_branch)
        return self._to_target(row)

    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, float(seconds)))
