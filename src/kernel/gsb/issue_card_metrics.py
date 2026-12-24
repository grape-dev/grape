from __future__ import annotations

import logging
import threading
from typing import Any

INVALID_IDENT_METRIC = "grape_gsb_issue_card_invalid_ident_total"

_log = logging.getLogger("devops-bot")

PROVIDERS = ("gitcode", "gitee", "github", "gitlab", "other")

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
                "invalid_ident": Counter(
                    INVALID_IDENT_METRIC,
                    "Issue idents that cannot be normalized to an issue card key, by provider.",
                    ["provider"],
                    registry=registry,
                ),
            }
        except ValueError:
            return False
        _INSTALLS.append(_inst)
        return True


def provider_of(repo_key: str) -> str:
    raw = str(repo_key or "").partition(":")[0].strip().lower()
    if not raw or raw == str(repo_key or "").strip().lower():
        raw = "gitcode"
    return raw if raw in PROVIDERS else "other"


def observe_invalid_ident(repo_key: str) -> str:
    provider = provider_of(repo_key)
    with _LOCK:
        for inst in _INSTALLS:
            try:
                inst["invalid_ident"].labels(provider=provider).inc()
            except Exception as _e:
                _log.debug(f"issue_card_metrics: counter inc failed: {_e}")
    return provider
