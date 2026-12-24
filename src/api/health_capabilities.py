
from __future__ import annotations

import importlib
import inspect
import logging
import re
from typing import Callable

log = logging.getLogger(__name__)

CAPABILITIES: dict[str, Callable[[], bool]] = {}

_ROUTE_MODULES: dict[str, tuple[str, ...]] = {
    "review.decide": (
        "src.domains.runtime.routes.issues",
        "src.domains.runtime.routes.reviews",
    ),
    "next_seq": (
        "src.domains.runtime.routes.runtime",
        "src.domains.runtime.routes.events",
    ),
}

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

_SEQ_PREFETCH_HINTS = frozenset({"next", "reserve", "peek"})

_REVIEW_DECIDE_HINTS = frozenset({"pass", "reject", "decide", "decision"})



def _bundle_builder():
    from src.domains.runtime.engine import takeover as _takeover

    return _takeover


def _takeover_bundle_v2() -> bool:
    return int(getattr(_bundle_builder(), "BUNDLE_SCHEMA_VERSION", 0) or 0) >= 2


def _skills_multi() -> bool:
    declared = getattr(_bundle_builder(), "BUNDLE_SKILL_MODEL", "") or ""
    return str(declared).strip().lower() == "multi"



def _candidate_modules(module_paths: tuple[str, ...]):
    for module_path in module_paths:
        try:
            yield importlib.import_module(module_path)
        except Exception as exc:
            log.debug(f"capabilities: probe module {module_path} unavailable: {exc}")


def _declares_endpoint_in_module(module, anchor: str, hints: frozenset[str]) -> bool:
    anchor_forms = (anchor, anchor + "s")
    router = getattr(module, "router", None)
    for route in getattr(router, "routes", None) or []:
        text = f"{getattr(route, 'path', '')} {getattr(route, 'operation_id', '') or ''}"
        toks = frozenset(t for t in _TOKEN_SPLIT_RE.split(text.lower()) if t)
        if toks & hints and any(form in toks for form in anchor_forms):
            return True
    return False


def _declares_endpoint(module_paths: tuple[str, ...], anchor: str, hints: frozenset[str]) -> bool:
    return any(_declares_endpoint_in_module(m, anchor, hints)
               for m in _candidate_modules(module_paths))


def _next_seq() -> bool:
    return _declares_endpoint(_ROUTE_MODULES["next_seq"], "seq", _SEQ_PREFETCH_HINTS)


def _review_decide() -> bool:
    for module_path in _ROUTE_MODULES["review.decide"]:
        try:
            module = importlib.import_module(module_path)
        except Exception as exc:
            log.debug(f"capabilities: probe module {module_path} unavailable: {exc}")
            continue
        if _declares_endpoint_in_module(module, "review", _REVIEW_DECIDE_HINTS) \
                and _accepts_takeover_review(module):
            return True
    return False


def _accepts_takeover_review(module) -> bool:
    if hasattr(module, "_takeover_review_context"):
        return True
    guard = getattr(module, "_session_devops_issue", None)
    if not callable(guard):
        return False
    try:
        return "allow_takeover_review" in inspect.signature(guard).parameters
    except (TypeError, ValueError):
        return False


CAPABILITIES.update({
    "takeover_bundle.v2": _takeover_bundle_v2,
    "skills.multi": _skills_multi,
    "next_seq": _next_seq,
    "review.decide": _review_decide,
})


def resolve_capabilities() -> list[str]:
    resolved: list[str] = []
    for name, predicate in CAPABILITIES.items():
        try:
            implemented = bool(predicate())
        except Exception as exc:
            log.debug(f"capabilities: predicate {name} failed: {exc}")
            implemented = False
        if implemented:
            resolved.append(name)
    return resolved
