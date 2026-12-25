from __future__ import annotations

from urllib.parse import quote

from src.kernel.issue_ident import native_issue_number
from src.kernel.repo_key import (
    issue_path_segment as _kernel_issue_path_segment,
    normalize_scheme,
    parse_repo_key,
    pr_path_segment as _kernel_pr_path_segment,
)


def _platform_card(provider: str):
    try:
        from src.domains.runtime.public import get_platform_card

        return get_platform_card(str(provider or "").lower())
    except Exception:
        return None


def _host(provider: str) -> str:
    card = _platform_card(provider)
    return str(getattr(card, "host", "") or "").strip().strip("/")


def _is_gitlab(provider: str) -> bool:
    card = _platform_card(provider)
    return str(getattr(card, "dialect", "") or "").strip().lower() == "gitlab"


def _scheme(provider: str) -> str:
    card = _platform_card(provider)
    return normalize_scheme(getattr(card, "scheme", ""), "https")


def repo_url(repo_key: str) -> str:
    provider, owner, name = parse_repo_key(str(repo_key or ""))
    host = _host(provider)
    if not (host and owner and name):
        return ""
    return f"{_scheme(provider)}://{host}/{owner}/{name}"


def issue_path_segment(repo_key: str) -> str:
    provider, _owner, _name = parse_repo_key(str(repo_key or ""))
    return _kernel_issue_path_segment(provider)


def issue_url(repo_key: str, issue_number) -> str:
    provider, owner, name = parse_repo_key(str(repo_key or ""))
    host = _host(provider)
    ident = native_issue_number(issue_number)
    if not (host and owner and name) or str(ident) == "":
        return ""
    segment = issue_path_segment(repo_key)
    return f"{_scheme(provider)}://{host}/{owner}/{name}/{segment}/{ident}"


def pr_path_segment(provider: str) -> str:
    return _kernel_pr_path_segment(str(provider or ""))


def pr_url(repo_key: str, pr_number) -> str:
    provider, owner, name = parse_repo_key(str(repo_key or ""))
    host = _host(provider)
    try:
        num = int(pr_number or 0)
    except (TypeError, ValueError):
        num = 0
    if not (host and owner and name) or num <= 0:
        return ""
    segment = pr_path_segment(provider)
    return f"{_scheme(provider)}://{host}/{owner}/{name}/{segment}/{num}"


def file_url(repo_key: str, path: str, ref: str = "") -> str:
    provider, owner, name = parse_repo_key(str(repo_key or ""))
    host = _host(provider)
    rel = str(path or "").strip().lstrip("/")
    if not (host and owner and name and rel):
        return ""
    branch = quote(str(ref or "").strip() or "main", safe="")
    rel_q = quote(rel, safe="/")
    segment = "-/blob" if _is_gitlab(provider) else "blob"
    return f"{_scheme(provider)}://{host}/{owner}/{name}/{segment}/{branch}/{rel_q}"
