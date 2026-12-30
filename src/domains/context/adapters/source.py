from __future__ import annotations

import logging
import os
from typing import Optional

from src.kernel.repo_key import parse_repo_key, to_repo_key

from ..domain.scope import repo_key_from_scope

log = logging.getLogger("devops-bot")


def _issue_number(unit_key: str) -> str:
    if ":" in unit_key:
        return unit_key.rsplit(":", 1)[1]
    return unit_key


def _resolve_token(repo_key: str) -> str:
    from src.domains.mgmt.public import get_repo_token_with_refresh
    token = get_repo_token_with_refresh(repo_key) or ""
    if token:
        return token
    from src.domains.mgmt.public import get_repo_token_for
    return get_repo_token_for(repo_key) or ""


def _client(repo_key: str, token: str):
    from src.domains.runtime.vcs.api_client import VcsApiClient
    provider, owner, repo = parse_repo_key(to_repo_key(repo_key))
    return VcsApiClient(provider, token, owner, repo)


def _max_snapshot_chars() -> int:
    try:
        return max(1, int(os.environ.get("GRAPE_CONTEXT_MAX_SNAPSHOT_CHARS", "200000")))
    except ValueError:
        return 200000


def _max_comments() -> int:
    try:
        return max(0, int(os.environ.get("GRAPE_CONTEXT_MAX_COMMENTS", "100")))
    except ValueError:
        return 100


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


def _normalize_issue(issue: dict, repo_key: str, number: str, comments: list) -> dict:
    labels = []
    raw_labels = issue.get("labels")
    if isinstance(raw_labels, list):
        for item in raw_labels:
            if isinstance(item, dict):
                labels.append(str(item.get("name") or ""))
            else:
                labels.append(str(item))
    comments_out = []
    max_chars = _max_snapshot_chars()
    remaining = max_chars
    for comment in (comments or [])[:_max_comments()]:
        if not isinstance(comment, dict):
            continue
        user = comment.get("user") or {}
        body = _clip(str(comment.get("body") or comment.get("note") or ""), max(0, remaining))
        if not body and remaining <= 0:
            break
        remaining -= len(body)
        comments_out.append({
            "author": str(user.get("login") or user.get("username") or comment.get("author") or ""),
            "body": body,
            "created_at": str(comment.get("created_at") or comment.get("created") or ""),
        })
        if remaining <= 0:
            break
    title = _clip(str(issue.get("title") or ""), max_chars)
    remaining = max(0, max_chars - len(title))
    body = _clip(str(issue.get("body") or issue.get("description") or ""), remaining)
    return {
        "repo_key": repo_key,
        "number": str(number),
        "title": title,
        "body": body,
        "state": str(issue.get("state") or ""),
        "labels": labels,
        "comments": comments_out,
        "url": str(issue.get("html_url") or issue.get("web_url") or ""),
    }


def _snapshot_markdown(snapshot: dict) -> str:
    lines = [
        f"# Issue #{snapshot.get('number')} {snapshot.get('title') or ''}".rstrip(),
        "",
        f"Repository: {snapshot.get('repo_key')}",
        f"State: {snapshot.get('state')}",
    ]
    if snapshot.get("labels"):
        lines.append(f"Labels: {', '.join(snapshot['labels'])}")
    if snapshot.get("url"):
        lines.append(f"URL: {snapshot['url']}")
    lines.extend(["", "## Description", "", snapshot.get("body") or ""])
    comments = snapshot.get("comments") or []
    if comments:
        lines.extend(["", "## Comments", ""])
        for idx, comment in enumerate(comments, 1):
            lines.append(f"### Comment {idx} by {comment.get('author') or 'unknown'}")
            lines.append("")
            lines.append(comment.get("body") or "")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


class IssueSourceAdapter:
    def __init__(self, token_resolver=None, client_factory=None) -> None:
        self.token_resolver = token_resolver or _resolve_token
        self.client_factory = client_factory or _client

    def fetch_result(self, scope: str, unit_key: str) -> tuple[str, Optional[dict]]:
        repo_key = repo_key_from_scope(scope)
        number = _issue_number(unit_key)
        if not repo_key or not number:
            return "invalid", None
        token = self.token_resolver(repo_key)
        if not token:
            return "transient", None
        try:
            client = self.client_factory(repo_key, token)
            issue = client.get_issue(int(number) if str(number).isdigit() else number)
            if isinstance(issue, dict) and str(issue.get("status_code", "")) == "404":
                return "missing", None
            if not isinstance(issue, dict) or issue.get("error") or issue.get("status_code"):
                return "transient", None
            comments = client.list_issue_comments(int(number) if str(number).isdigit() else number)
            snapshot = _normalize_issue(issue, repo_key, number, comments)
            snapshot["markdown"] = _snapshot_markdown(snapshot)
            return "ok", snapshot
        except Exception as exc:
            log.warning(f"context source fetch failed repo={repo_key} unit={unit_key}: {exc}")
            return "transient", None

    def fetch_issue_result(self, scope: str, unit_key: str) -> tuple[str, Optional[dict]]:
        return self.fetch_result(scope, unit_key)

    def fetch_issue(self, scope: str, unit_key: str) -> Optional[dict]:
        status, snapshot = self.fetch_result(scope, unit_key)
        return snapshot if status == "ok" else None


class KnowledgeSourceAdapter:
    def __init__(self, sources: Optional[dict[str, object]] = None, *,
                 issue_source=None) -> None:
        self.sources: dict[str, object] = dict(sources or {})
        if issue_source is not None:
            self.sources["issue"] = issue_source

    def register(self, source_type: str, source) -> None:
        kind = str(source_type or "").strip()
        if not kind:
            raise ValueError("source_type is required")
        self.sources[kind] = source

    def fetch_result(self, scope: str, unit_key: str) -> tuple[str, Optional[dict]]:
        key = str(unit_key or "")
        if not key.startswith("knowledge:"):
            return "invalid", None
        source_key = key[len("knowledge:"):].strip()
        source_type, sep, rest = source_key.partition(":")
        if not sep or not source_type or not rest:
            return "invalid", None
        source = self.sources.get(source_type)
        if source is None:
            return "invalid", None
        status, snapshot = source.fetch_result(scope, source_key)
        if status == "ok" and snapshot is not None:
            snapshot = dict(snapshot)
            snapshot["source_key"] = source_key
            snapshot["source_type"] = source_type
        return status, snapshot


class SourceRouter:
    def __init__(self, issue_source=None, knowledge_source=None) -> None:
        self.issue_source = issue_source or IssueSourceAdapter()
        self.knowledge_source = knowledge_source or KnowledgeSourceAdapter(
            issue_source=self.issue_source)

    def register(self, source_type: str, source) -> None:
        self.knowledge_source.register(source_type, source)

    def fetch_result(self, scope: str, unit_key: str) -> tuple[str, Optional[dict]]:
        key = str(unit_key or "")
        if key.startswith("knowledge:"):
            return self.knowledge_source.fetch_result(scope, key)
        if key.startswith("issue:"):
            return self.issue_source.fetch_result(scope, key)
        return "invalid", None
