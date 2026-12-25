
from __future__ import annotations

__all__ = [
    "LOCAL_BASELINE_PREFIX",
    "REPO_DEFAULT_SOURCE",
    "SCENE_INJECTED_SOURCE",
    "expected_baseline_source",
    "is_local_baseline_sentinel",
    "strip_branch_ref",
]

LOCAL_BASELINE_PREFIX = "local-"

SCENE_INJECTED_SOURCE = "scene_injected"
REPO_DEFAULT_SOURCE = "repo_default"

_REF_PREFIXES = (
    "refs/remotes/origin/",
    "remotes/origin/",
    "refs/heads/",
    "origin/",
)


def strip_branch_ref(value) -> str:
    name = str(value or "").strip()
    for prefix in _REF_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def is_local_baseline_sentinel(value) -> bool:
    name = strip_branch_ref(value)
    return bool(name) and name.lower().startswith(LOCAL_BASELINE_PREFIX)


def expected_baseline_source(resolved, requested, fallback_reason="") -> str:
    resolved_name = strip_branch_ref(resolved)
    requested_name = strip_branch_ref(requested)
    if (requested_name and resolved_name == requested_name
            and not str(fallback_reason or "").strip()):
        return SCENE_INJECTED_SOURCE
    return REPO_DEFAULT_SOURCE
