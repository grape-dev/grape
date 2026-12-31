"""Local engine exclusion list (``RUNTIME_EXCLUDE_ENGINES``).

The exclusion predicate is a pure function of the env var plus the descriptor
registry: tokens are canonical/alias normalized, and an excluded descriptor
expands to every descriptor sharing the same ``discover.cli`` so no sibling
descriptor can still spawn the excluded CLI. Composite runtime names match on
their first (engine slot) segment.
"""
from __future__ import annotations

import logging
import os

from src.domains.runtime.engine import obs_counter as _obs_counter_mod

log = logging.getLogger(__name__)

ENV_VAR = "RUNTIME_EXCLUDE_ENGINES"

# A13: exclusion decisions must be searchable by operator (which entry skipped
# which engine) without grepping env vars. Counter stays None when the worker
# image has no prometheus_client; registration failure must not block discovery.
_COUNTER_ANCHOR = "_grape_runtime_engine_exclude_total"
_exclude_total = None
try:  # pragma: no cover - main controller image always has prometheus_client
    _exclude_total = _obs_counter_mod.register(
        _COUNTER_ANCHOR,
        "grape_runtime_engine_exclude_total",
        "local engine exclusion decisions by entry and engine (issue #6651)",
        ["entry", "engine"])
except Exception as _e:  # noqa: BLE001
    _exclude_total = None
    log.warning("engine exclude counter unavailable: %s: %s", type(_e).__name__, _e)

_last_logged_raw: str | None = None


_DESCRIPTOR_LOAD_ERRORS = (ImportError, AttributeError, KeyError, OSError, TypeError, ValueError)


def _norm_token(token: str) -> str:
    raw = (token or "").strip().lower()
    if not raw:
        return ""
    try:
        from src.domains.runtime.engine.instances import canonical_engine_exact
        canonical = canonical_engine_exact(raw)
    except _DESCRIPTOR_LOAD_ERRORS as _e:
        log.warning("engine exclude canonical normalization failed, using raw token: %s: %s",
                    type(_e).__name__, _e)
        canonical = ""
    return canonical or raw


def _expand_cli_closure(tokens: set[str]) -> frozenset[str]:
    """Add every descriptor whose ``discover.cli`` is excluded by ``tokens``."""
    names = set(tokens)
    try:
        from src.domains.runtime.engine.descriptor import get_registry
        dmap = get_registry().discover_map()
    except _DESCRIPTOR_LOAD_ERRORS as _e:
        log.warning("engine exclude CLI closure unavailable, using explicit tokens: %s: %s",
                    type(_e).__name__, _e)
        return frozenset(names)
    cli_of: dict[str, str] = {}
    for canonical, info in (dmap or {}).items():
        cli = str((info or {}).get("cli") or "").strip().lower()
        if cli:
            cli_of[str(canonical).strip().lower()] = cli
    excluded_clis: set[str] = set()
    for token in names:
        if token in cli_of:
            excluded_clis.add(cli_of[token])
        for cli in cli_of.values():
            if cli == token:
                excluded_clis.add(cli)
    for canonical, cli in cli_of.items():
        if cli in excluded_clis:
            names.add(canonical)
    return frozenset(names)


def excluded_engines() -> frozenset[str]:
    global _last_logged_raw
    raw = (os.environ.get(ENV_VAR) or "").strip()
    if not raw:
        return frozenset()
    out = set()
    for token in raw.split(","):
        norm = _norm_token(token)
        if norm:
            out.add(norm)
    expanded = _expand_cli_closure(out)
    if raw != _last_logged_raw:
        # Startup-visible record so a typo'd key or stale env file can be
        # distinguished from "engine not installed".
        log.info("RUNTIME_EXCLUDE_ENGINES active: raw=%r normalized=%s",
                 raw, sorted(expanded))
        _last_logged_raw = raw
    return expanded


def _record_exclusion(entry: str, engine_name: str) -> None:
    log.debug("local engine excluded by RUNTIME_EXCLUDE_ENGINES: entry=%s engine=%s",
              entry, engine_name)
    _obs_counter_mod.increment(
        _exclude_total, entry=entry or "unknown", engine=engine_name or "unknown")


def filter_excluded(rows, entry: str = "check", key: str = "name") -> list:
    return [r for r in (rows or [])
            if isinstance(r, dict) and not is_engine_excluded(r.get(key), entry=entry)]


def is_engine_excluded(engine_name: str | None, entry: str = "check") -> bool:
    name = (engine_name or "").strip().lower()
    if not name:
        return False
    excluded = excluded_engines()
    if not excluded:
        return False
    hit = False
    if name in excluded:
        hit = True
    elif _norm_token(name) in excluded:
        hit = True
    elif ":" in name:
        slot = name.split(":", 1)[0].strip()
        if slot and (slot in excluded or _norm_token(slot) in excluded):
            hit = True
    if hit:
        _record_exclusion(entry, name)
    return hit
