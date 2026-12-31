from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol, Any

from src.domains.runtime.engine.dispatch_block_keys import (
    DISPATCH_BLOCK_ANOMALY_KEY,
    DISPATCH_BLOCK_CAPACITY_KEY,
    DISPATCH_BLOCK_EXECUTOR_KEY,
    DISPATCH_BLOCK_UNAVAILABLE_KEY,
)

log = logging.getLogger(__name__)

CLAIM_REJECT_EXECUTOR_UNVERIFIED = "executor_unverified"
CLAIM_REJECT_ENGINE_SATURATED = "engine_saturated"
CLAIM_REJECT_WORKER_SATURATED = "worker_saturated"
CLAIM_REJECT_PROVIDER_AT_CAPACITY = "provider_at_capacity"

DISPATCH_BLOCK_SPECS: dict[str, dict] = {
    "low_score": {
        "label_key": DISPATCH_BLOCK_ANOMALY_KEY,
        "detail_key": "engine_block_detail_low_score",
        "params": (("score", "health_score"), ("threshold", "threshold")),
    },
    "consecutive_failures": {
        "label_key": DISPATCH_BLOCK_ANOMALY_KEY,
        "detail_key": "engine_block_detail_consecutive",
        "params": (("count", "consecutive_failures"), ("threshold", "threshold")),
    },
    "heartbeat_lost": {
        "label_key": DISPATCH_BLOCK_ANOMALY_KEY,
        "detail_key": "engine_block_detail_heartbeat",
        "params": (("age", "heartbeat.age_seconds"),
                   ("timeout", "heartbeat.timeout_seconds")),
    },
    "health_unavailable": {
        "label_key": DISPATCH_BLOCK_UNAVAILABLE_KEY,
        "detail_key": "",
        "params": (),
    },
    "engine_missing": {
        "label_key": DISPATCH_BLOCK_UNAVAILABLE_KEY,
        "detail_key": "",
        "params": (),
    },
    CLAIM_REJECT_EXECUTOR_UNVERIFIED: {
        "label_key": DISPATCH_BLOCK_EXECUTOR_KEY,
        "detail_key": "engine_block_detail_executor",
        "params": (("probe", "probe_status"),),
    },
    CLAIM_REJECT_ENGINE_SATURATED: {
        "label_key": DISPATCH_BLOCK_CAPACITY_KEY,
        "detail_key": "engine_block_detail_concurrency",
        "params": (("active", "active"), ("max", "max_concurrent")),
    },
    CLAIM_REJECT_PROVIDER_AT_CAPACITY: {
        "label_key": DISPATCH_BLOCK_CAPACITY_KEY,
        "detail_key": "engine_block_detail_capacity",
        "params": (("active", "active"), ("max", "max_sandboxes")),
    },
    CLAIM_REJECT_WORKER_SATURATED: {
        "label_key": DISPATCH_BLOCK_CAPACITY_KEY,
        "detail_key": "engine_block_detail_worker",
        "params": (("active", "active"), ("max", "max_concurrent")),
    },
}

DEFAULT_DISPATCH_BLOCK_SPEC: dict = {
    "label_key": DISPATCH_BLOCK_ANOMALY_KEY,
    "detail_key": "",
    "params": (),
}


def _detail_value(detail: dict, path: str):
    cur = detail
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur.get(part)
    return cur


def dispatch_block_presentation(reason: str, detail: dict | None = None) -> dict:
    spec = DISPATCH_BLOCK_SPECS.get(str(reason or ""), DEFAULT_DISPATCH_BLOCK_SPEC)
    detail = detail if isinstance(detail, dict) else {}
    params = {}
    for name, path in spec.get("params") or ():
        value = _detail_value(detail, path)
        params[name] = "-" if value is None or value == "" else value
    return {
        "label_key": spec["label_key"],
        "detail_key": spec["detail_key"],
        "detail_params": params,
    }


def has_verified_executor(probe_status: str, worker_version: str,
                          credential_id: int = 0, installed=None,
                          healthy=None, backend_status: str = "",
                          cooldown_gate_passed: bool = False,
                          status=None, last_seen_at=None) -> bool:
    from src.domains.runtime.engine.service import _has_verified_executor
    return _has_verified_executor(
        probe_status, worker_version, credential_id=credential_id,
        installed=installed, healthy=healthy, backend_status=backend_status,
        cooldown_gate_passed=cooldown_gate_passed,
        status=status, last_seen_at=last_seen_at)


@dataclass(frozen=True)
class ClaimDecision:
    allowed: bool
    reason: str = ""


class ClaimPredicate(Protocol):

    def check(self, task: dict, runtime_id: int) -> ClaimDecision:
        ...


class ClaimPredicateChain:

    def __init__(self, predicates: list[ClaimPredicate] | None = None):
        self._predicates = predicates or []

    def check(self, task: dict, runtime_id: int) -> ClaimDecision:
        for p in self._predicates:
            try:
                decision = p.check(task, runtime_id)
            except Exception as e:
                log.error(f"predicate {type(p).__name__} raised (fail-open): {e}")
                return ClaimDecision(allowed=True)
            if not decision.allowed:
                return decision
        return ClaimDecision(allowed=True)

    def add(self, predicate: ClaimPredicate):
        self._predicates.append(predicate)


class LlmCredentialPredicate:

    def __init__(self, credential_reader=None):
        self._reader = credential_reader

    def _get_reader(self):
        if self._reader is None:
            from src.domains.runtime.agents.sandbox.repository import SandboxRepository
            self._reader = SandboxRepository()
        return self._reader

    def check(self, task: dict, runtime_id: int) -> ClaimDecision:
        runtime_type = task.get("runtime_type", "")
        if runtime_type != "cloud":
            return ClaimDecision(allowed=True)

        user_id = task.get("user_id", 0) or 0
        if not user_id:
            return ClaimDecision(allowed=True)

        try:
            reader = self._get_reader()
            import json as _json
            _ri = _json.loads(task.get("runtime_info") or "{}")
            engine_type = _ri.get("engine_type", "") or ""
            llm_env = reader.query_llm_env(user_id, engine_type)
            if llm_env and llm_env.get("_LLM_API_KEY"):
                return ClaimDecision(allowed=True)
        except Exception as e:
            log.error(f"LlmCredentialPredicate: query failed (fail-open): {e}")
            return ClaimDecision(allowed=True)

        return ClaimDecision(
            allowed=False,
            reason=f"user {user_id} has no LLM credentials, cloud sandbox skipped"
        )
