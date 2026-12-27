from __future__ import annotations

from typing import Any

_COUNTERS: list = []


def install(registry: Any) -> None:
    try:
        from prometheus_client import Counter
    except Exception:
        return

    try:
        counter = Counter(
            "grape_repo_bot_legacy_fallback_total",
            "RepoBotToken resolutions served from the managed_repos legacy credential "
            "column because grape_t_repo_credentials (cred_type='bot') missed.",
            ["provider", "repo"],
            registry=registry,
        )
    except ValueError:
        return
    _COUNTERS.append(counter)

    try:
        judge = Counter(
            "grape_credential_legacy_judge_degrade_total",
            "Credential-completeness judgement ran without the legacy credential "
            "columns because a dependency degraded (probe/card/statement).",
            ["source"],
            registry=registry,
        )
    except ValueError:
        return
    _JUDGE_COUNTERS.append(judge)


_JUDGE_COUNTERS: list = []


def observe_judge_degrade(source: str) -> None:
    if not _JUDGE_COUNTERS:
        return
    for counter in _JUDGE_COUNTERS:
        counter.labels(source=str(source or "")).inc()


def observe_legacy_fallback(provider: str, repo: str) -> None:
    if not _COUNTERS:
        return
    for counter in _COUNTERS:
        counter.labels(provider=str(provider or ""), repo=str(repo or "")).inc()


def repo_labels(repo_key: str) -> "tuple[str, str]":
    try:
        from src.kernel.repo_key import from_repo_key, parse_repo_key

        provider, _owner, _repo = parse_repo_key(repo_key or "")
        return str(provider or ""), str(from_repo_key(repo_key or ""))
    except Exception:
        return "", str(repo_key or "")
