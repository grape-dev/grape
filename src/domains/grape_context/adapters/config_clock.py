from __future__ import annotations

import copy
import json
import os
import time
from typing import Any

from src.domains.grape_context.domain.models import SourceBinding, TargetConfig

# Numeric rationale (B2 five-source gate): defaults are provisional until a concrete
# measurement supports them; each value is overridable from the config file (or the
# named environment variable) and its inline <undecided: ...> names the missing evidence.
_DEFAULTS: dict[str, Any] = {
    # Coalesces repeated issue webhooks into one pending regeneration.
    # Override: config file or GRAPE_CONTEXT_MIN_REGENERATION_INTERVAL.
    # <undecided: issue webhook burst interval and acceptable regeneration latency>
    "min_regeneration_interval": 60,
    # Aggregate drift check cadence for similar.md consolidation.
    # Override: config file or GRAPE_CONTEXT_AGGREGATE_INTERVAL_SECONDS.
    # <undecided: required aggregate freshness and issue-set churn rate>
    "aggregate_interval_seconds": 86400,
    # Published-file hash verification cadence.
    # Override: config file or GRAPE_CONTEXT_GOVERNANCE_INTERVAL_SECONDS.
    # <undecided: tolerated duration of undetected manual edits>
    "governance_interval_seconds": 3600,
    # Configuration/rendering evolution check cadence.
    # Override: config file or GRAPE_CONTEXT_EVOLUTION_INTERVAL_SECONDS.
    # <undecided: tolerated propagation delay for config and rendering changes>
    "evolution_interval_seconds": 3600,
    # Exponential backoff for source/extraction failures.
    # Override: config file.
    # <undecided: dependency failure recovery-time distribution>
    "retry_backoff_base": 30,
    "retry_backoff_cap": 3600,
    # Exponential backoff for publish/merge failures.
    # Override: config file.
    # <undecided: VCS merge and commit failure recovery-time distribution>
    "publish_backoff_base": 60,
    "publish_backoff_cap": 3600,
    # Distributed target lock; renewal runs at one third of the TTL so a renewal can
    # fail twice before expiry. Override: config file or GRAPE_CONTEXT_LOCK_TTL.
    # <undecided: P99 publish duration under production repository sizes>
    "lock_ttl": 120,
    # Work lease must cover the longest single-unit evaluation; settings() raises this
    # floor to 1.5x the configured extraction budget so a second scheduler cannot
    # reclaim an in-flight unit before its backend timeout. Override: config file.
    # <undecided: P99 end-to-end unit evaluation duration>
    "claim_lease_seconds": 900,
    # Wall-clock budget for claiming new work in one due scan.
    # Override: config file or GRAPE_CONTEXT_SCAN_TIME_LIMIT_SECONDS.
    # <undecided: due-scan wall-clock P99 at production target volume>
    "scan_time_limit_seconds": 300,
    # Per-target claim budget and ready-batch read limit.
    # Override: config file.
    # <undecided: publish batch size and per-scan throughput measurement>
    "per_target_scan_limit": 50,
    "list_ready_limit": 50,
    # Maximum delivery attempts for the management webhook inbox before a row is
    # dropped with an error log; matches the platform webhook inbox retry budget.
    # Override: config file.
    # <undecided: sustained webhook failure rate and dead-letter retention requirement>
    "webhook_max_attempts": 5,
    # Retain consumed delivery IDs so a platform redelivery cannot re-run the same
    # event; matches the platform webhook inbox dead/archive retention.
    # Override: config file.
    # <undecided: platform webhook replay window requirement>
    "webhook_retention_seconds": 604800,
    # Number of issue images fetched and sent to the extractor.
    # Override: config file.
    # <undecided: issue image count distribution and vision token budget>
    "asset_max_images": 8,
    # Image download timeout and byte cap.
    # Override: config file.
    # <undecided: image host response-time P99 and issue image size distribution>
    "asset_timeout_seconds": 20,
    "asset_max_bytes": 10 * 1024 * 1024,
    # Parallel VCS reads while loading published files; bounded to avoid bursting
    # upstream API rate limits. Override: config file.
    # <undecided: VCS API rate-limit budget and published file count per target>
    "published_fetch_concurrency": 4,
    # Timeout for git clone/fetch/push operations.
    # Override: config file.
    # <undecided: git operation P99 duration over target repository sizes>
    "git_timeout_seconds": 300,
    "extractor_backend": "llm",
    "llm": {
        "base_url": "",
        "model": "",
        "api_key_env": "GRAPE_CONTEXT_LLM_API_KEY",
        # Override: config file.
        # <undecided: configured LLM provider response-time P99>
        "timeout": 120,
        # Override: config file.
        # <undecided: vision token budget and issue image count distribution>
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
        # Override: config file.
        # <undecided: worker extraction P99 duration and task timeout policy>
        "timeout_seconds": 600,
        # Override: config file.
        # <undecided: acceptable task-result latency versus poll load on agent_tasks>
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
