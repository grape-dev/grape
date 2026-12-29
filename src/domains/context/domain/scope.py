from __future__ import annotations

from src.kernel.repo_key import canonical_repo_key, to_repo_key

SCOPE_REPO = "repo"
SCOPE_ORG = "org"


def scope_for_repo(repo_key: str) -> str:
    return f"{SCOPE_REPO}:{canonical_repo_key(to_repo_key(repo_key))}"


def scope_for_org(org_id: str) -> str:
    value = str(org_id or "").strip()
    return f"{SCOPE_ORG}:{value}" if value else ""


def _parts(scope: str) -> tuple[str, str]:
    text = str(scope or "")
    kind, sep, rest = text.partition(":")
    if sep != ":" or kind not in (SCOPE_REPO, SCOPE_ORG):
        return "", ""
    rest = rest.strip()
    if not rest or any(ch.isspace() for ch in rest):
        return "", ""
    if kind == SCOPE_ORG:
        if "/" in rest or ":" in rest:
            return "", ""
        return kind, rest
    provider, sep2, path = rest.partition(":")
    if sep2 != ":" or not provider or not path or any(ch.isspace() for ch in provider):
        return "", ""
    segments = path.split("/")
    if len(segments) < 2 or any(not segment for segment in segments):
        return "", ""
    return kind, rest


def scope_kind(scope: str) -> str:
    return _parts(scope)[0]


def is_valid_scope(scope: str) -> bool:
    return bool(scope_kind(scope))


def repo_key_from_scope(scope: str) -> str:
    kind, rest = _parts(scope)
    if kind != SCOPE_REPO:
        return ""
    return canonical_repo_key(to_repo_key(rest))


def org_id_from_scope(scope: str) -> str:
    kind, rest = _parts(scope)
    return rest if kind == SCOPE_ORG else ""
