from __future__ import annotations

import logging
import threading
from typing import Any

log = logging.getLogger(__name__)

METRIC = "grape_user_attribution_total"

OUTCOME_IDENTITY_HIT = "identity_hit"
OUTCOME_UM_HIT = "um_hit"
OUTCOME_BOT_HIT = "bot_hit"
OUTCOME_MISS = "miss"
OUTCOME_PENDING_CLAIM = "pending_claim"
OUTCOME_OTHER = "other"

_LABEL_MAX_LEN = 32
_REPO_LABEL_MAX_LEN = 191

OUTCOMES = (OUTCOME_IDENTITY_HIT, OUTCOME_UM_HIT, OUTCOME_BOT_HIT,
            OUTCOME_MISS, OUTCOME_PENDING_CLAIM, OUTCOME_OTHER)

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            counter = Counter(
                METRIC,
                "Issue/event attribution resolutions by outcome, provider and repo (Issue #6125).",
                ["outcome", "provider", "repo"],
                registry=registry,
            )
        except (ImportError, ValueError):
            return False
        _INSTALLS.append({"registry": registry, "counter": counter})
        return True


def reset_installs() -> None:
    with _LOCK:
        _INSTALLS.clear()


def _norm_outcome(outcome: Any) -> str:
    o = str(outcome or "").strip().lower()
    return o if o in OUTCOMES else OUTCOME_OTHER


def _norm_provider(provider: Any) -> str:
    p = str(provider or "").strip().lower()
    if not p or len(p) > _LABEL_MAX_LEN or not p.isascii():
        return "other"
    return p


def _norm_repo(repo: Any) -> str:
    r = str(repo or "").strip()
    return r[:_REPO_LABEL_MAX_LEN]


def record(outcome: str, provider: Any = "", repo: Any = "") -> None:
    o = _norm_outcome(outcome)
    p = _norm_provider(provider)
    r = _norm_repo(repo)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["counter"].labels(outcome=o, provider=p, repo=r).inc()
        except (ValueError, TypeError, AttributeError, RuntimeError) as e:
            log.debug(f"user_attribution metric inc skipped: {e}")
