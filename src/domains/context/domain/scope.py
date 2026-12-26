from __future__ import annotations

from src.kernel.repo_key import canonical_repo_key, to_repo_key


def scope_for_repo(repo_key: str) -> str:
    return f"repo:{canonical_repo_key(to_repo_key(repo_key))}"


def repo_key_from_scope(scope: str) -> str:
    if not scope.startswith("repo:"):
        return ""
    return canonical_repo_key(to_repo_key(scope[len("repo:"):]))
