from __future__ import annotations

import logging
import threading
from typing import Any

_log = logging.getLogger(__name__)

REJECT_REASONS = ("token_mismatch", "signature_mismatch", "missing_credentials",
                  "unmanaged", "other")

DELIVERIES_METRIC = "grape_webhook_deliveries_total"
REJECTED_METRIC = "grape_webhook_rejected_total"
ALIGNMENT_METRIC = "grape_webhook_alignment_total"

_LOCK = threading.Lock()
_INSTALLS: list[dict] = []


def install(registry: Any) -> bool:
    with _LOCK:
        if any(inst["registry"] is registry for inst in _INSTALLS):
            return False
        try:
            from prometheus_client import Counter

            _inst = {
                "registry": registry,
                "alignment": Counter(
                    ALIGNMENT_METRIC,
                    "Webhook secret alignment/reconcile outcomes, by provider and outcome.",
                    ["provider", "outcome"],
                    registry=registry,
                ),
                "deliveries": Counter(
                    DELIVERIES_METRIC,
                    "Webhook deliveries that reached verification with a parsed repository.",
                    ["provider"],
                    registry=registry,
                ),
                "rejected": Counter(
                    REJECTED_METRIC,
                    "Webhook deliveries rejected by the platform (enum reason), by provider.",
                    ["provider", "reason"],
                    registry=registry,
                ),
            }
        except (ImportError, ValueError):
            return False
        _INSTALLS.append(_inst)
        return True


def reset_installs() -> None:
    with _LOCK:
        _INSTALLS.clear()


def _norm_provider(provider) -> str:
    p = str(provider or "").strip().lower()
    if not p or len(p) > 32 or not p.isascii():
        return "other"
    return p


def _norm_reason(reason) -> str:
    r = str(reason or "").strip().lower()
    return r if r in REJECT_REASONS else "other"


def record_delivery(provider) -> None:
    p = _norm_provider(provider)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["deliveries"].labels(provider=p).inc()
        except Exception:
            pass


def record_reject(provider, reason) -> None:
    p = _norm_provider(provider)
    r = _norm_reason(reason)
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["rejected"].labels(provider=p, reason=r).inc()
        except Exception:
            pass


ALIGNMENT_OUTCOMES = ("aligned", "pending", "rebuilt", "cleared", "failed", "cooled",
                      "admin_required", "repo_moved", "repo_deleted", "credential_denied",
                      "reconcile_reused", "reconcile_missing", "reconcile_unknown",
                      "skipped_cross_org", "skipped_unowned", "skipped_cooldown",
                      "skipped_lease_busy", "skipped_ownership_unknown",
                      "lease_degraded", "cooldown_query_error", "cooldown_set_failed")


def record_alignment(provider, outcome) -> None:
    p = _norm_provider(provider)
    o = str(outcome or "").strip().lower()
    if o not in ALIGNMENT_OUTCOMES:
        o = "other"
    with _LOCK:
        insts = list(_INSTALLS)
    for inst in insts:
        try:
            inst["alignment"].labels(provider=p, outcome=o).inc()
        except Exception as e:
            _log.debug(f"webhook_metrics: alignment counter missing "
                       f"(provider={p}, outcome={o}): {e}")
