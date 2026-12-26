from __future__ import annotations


def scope_for_repo(repo_key: str) -> str:
    return f"repo:{repo_key}"


def repo_key_from_scope(scope: str) -> str:
    if not scope.startswith("repo:"):
        return ""
    return scope[len("repo:"):]
