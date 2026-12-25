from __future__ import annotations

import re
from datetime import datetime, timezone

from src.kernel import db_registry
from src.kernel.config import log

TABLE = "grape_t_pr_review_anchor"

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

ERROR_NOT_FOUND = "PR_REVIEW_ANCHOR_NOT_FOUND"
ERROR_INVALID = "PR_REVIEW_ANCHOR_INVALID"
ERROR_READ = "PR_REVIEW_ANCHOR_READ_ERROR"
ERROR_WRITE = "PR_REVIEW_ANCHOR_WRITE_ERROR"

SOURCE_PLATFORM = "platform_anchor"
SOURCE_PR_COMMENT = "pr_comment"


class AnchorInvalid(ValueError):

    def __init__(self, detail: str = ""):
        self.detail = detail or ""
        super().__init__(f"{ERROR_INVALID}: {self.detail}")


class AnchorReadError(RuntimeError):

    def __init__(self, repo_key: str = "", pr_number="", detail: str = ""):
        self.repo_key = repo_key or ""
        self.pr_number = str(pr_number or "")
        self.detail = detail or ""
        super().__init__(
            f"{ERROR_READ}: read repo={self.repo_key!r} pr=#{self.pr_number!r} "
            f"failed: {self.detail}")


class AnchorWriteError(RuntimeError):

    def __init__(self, repo_key: str = "", pr_number="", detail: str = ""):
        self.repo_key = repo_key or ""
        self.pr_number = str(pr_number or "")
        self.detail = detail or ""
        super().__init__(
            f"{ERROR_WRITE}: write repo={self.repo_key!r} pr=#{self.pr_number!r} "
            f"failed: {self.detail}")


def normalize_sha(value) -> str:
    return str(value or "").strip().lower()


def valid_sha(value) -> bool:
    return bool(_SHA_RE.match(normalize_sha(value)))


def normalize_pr(pr_number) -> int:
    try:
        num = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _row_to_anchor(row, cols) -> dict | None:
    if not row:
        return None
    data = dict(zip(cols, row))
    try:
        pr_num = int(data.get("pr_number") or 0)
    except (TypeError, ValueError):
        pr_num = 0
    return {
        "repo_key": str(data.get("repo_key") or ""),
        "pr_number": pr_num,
        "reviewed_head_sha": normalize_sha(data.get("reviewed_head_sha")),
        "anchor_source": str(data.get("anchor_source") or ""),
        "updated_by": str(data.get("updated_by") or ""),
        "updated_at": str(data.get("updated_at") or ""),
    }


def read_anchor(repo_key: str, pr_number) -> dict | None:
    _pr = normalize_pr(pr_number)
    if not repo_key or not _pr:
        return None
    try:
        with db_registry.cursor_for("runtime") as c:
            c.execute(
                f"SELECT repo_key, pr_number, reviewed_head_sha, anchor_source, "
                f"updated_by, updated_at FROM {TABLE} "
                "WHERE repo_key=? AND pr_number=?", (repo_key, _pr))
            row = c.fetchone()
            cols = [d[0] for d in (c.description or [])]
        return _row_to_anchor(row, cols)
    except Exception as e:
        log.warning(f"pr_review_anchor: read failed repo={repo_key} pr=#{_pr}: {e}")
        raise AnchorReadError(repo_key, _pr, str(e)) from e


def upsert_anchor(repo_key: str, pr_number, reviewed_head_sha: str, *,
                  anchor_source: str = SOURCE_PLATFORM,
                  updated_by: str = "") -> dict:
    _pr = normalize_pr(pr_number)
    if not repo_key:
        raise AnchorInvalid("repo_key 必填")
    if not _pr:
        raise AnchorInvalid("pr_number 必须为正整数")
    sha = normalize_sha(reviewed_head_sha)
    if not valid_sha(sha):
        raise AnchorInvalid(f"reviewed_head_sha 必须是 40 位十六进制提交，收到 {sha!r}")
    source = str(anchor_source or "").strip() or SOURCE_PLATFORM
    actor = str(updated_by or "").strip()
    now = _utc_now()
    try:
        with db_registry.transaction_for("runtime") as c:
            c.execute(
                f"INSERT INTO {TABLE} "
                "(repo_key, pr_number, reviewed_head_sha, anchor_source, "
                "updated_by, updated_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(repo_key, pr_number) DO UPDATE SET "
                "updated_at=CASE WHEN "
                "reviewed_head_sha=excluded.reviewed_head_sha "
                "AND anchor_source=excluded.anchor_source "
                "AND updated_by=excluded.updated_by "
                "THEN updated_at ELSE excluded.updated_at END, "
                "reviewed_head_sha=excluded.reviewed_head_sha, "
                "anchor_source=excluded.anchor_source, "
                "updated_by=excluded.updated_by",
                (repo_key, _pr, sha, source, actor, now))
    except AnchorInvalid:
        raise
    except Exception as e:
        log.warning(f"pr_review_anchor: upsert failed repo={repo_key} pr=#{_pr}: {e}")
        raise AnchorWriteError(repo_key, _pr, str(e)) from e
    return read_anchor(repo_key, _pr) or {
        "repo_key": repo_key, "pr_number": _pr, "reviewed_head_sha": sha,
        "anchor_source": source, "updated_by": actor, "updated_at": now,
    }


def _comment_sort_key(comment: dict) -> tuple:
    ts = (comment.get("created_at") or comment.get("created_on")
          or comment.get("updated_at") or "")
    cid = comment.get("id")
    try:
        num = int(cid) if not isinstance(cid, bool) else 0
    except (TypeError, ValueError):
        num = 0
    return (str(ts), num)


def _trusted_bot_login(repo_key: str) -> str:
    try:
        from src.domains.runtime.pipeline.event_pipeline import _resolve_bot_username
        return str(_resolve_bot_username(repo_key) or "").strip().lower()
    except Exception as e:
        log.warning(f"pr_review_anchor: resolve trusted bot login failed "
                    f"repo={repo_key}: {e}")
        return ""


def _comment_author_login(comment: dict) -> str:
    _who = comment.get("user") or comment.get("author") or {}
    return str(_who.get("login") or _who.get("username") or "").strip().lower()


def _parse_pr_comment_anchor(repo_key: str, pr_number: int) -> str:
    if not repo_key or not pr_number:
        return ""
    _trusted = _trusted_bot_login(repo_key)
    if not _trusted:
        log.warning("pr_review_anchor: trusted bot login unresolved "
                    f"repo={repo_key} pr=#{pr_number}, ignore PR comment fallback")
        return ""
    try:
        from src.domains.runtime.vcs.api_client import create_client
        comments = create_client(repo_key).list_pr_comments(int(pr_number))
    except Exception as e:
        log.warning(f"pr_review_anchor: list PR comments failed repo={repo_key} "
                    f"pr=#{pr_number}: {e}")
        return ""
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        extract_sha_from_text,
    )
    _ordered = sorted(
        (c for c in (comments or []) if isinstance(c, dict)),
        key=_comment_sort_key, reverse=True)
    for comment in _ordered:
        body = str(comment.get("body") or "")
        if not body.lstrip().lower().startswith("[qa agent]"):
            continue
        if _comment_author_login(comment) != _trusted:
            continue
        sha = extract_sha_from_text(body)
        if sha:
            return sha
    return ""


def resolve_reviewed_head(repo_key: str, pr_number) -> dict:
    _pr = normalize_pr(pr_number)
    out = {"reviewed_head_sha": "", "anchor_source": "", "from_platform": False}
    if not repo_key or not _pr:
        return out
    try:
        anchor = read_anchor(repo_key, _pr)
    except AnchorReadError:
        anchor = None
    if anchor and anchor.get("reviewed_head_sha"):
        out["reviewed_head_sha"] = anchor["reviewed_head_sha"]
        out["anchor_source"] = anchor.get("anchor_source") or SOURCE_PLATFORM
        out["from_platform"] = True
        return out
    sha = _parse_pr_comment_anchor(repo_key, _pr)
    if sha:
        out["reviewed_head_sha"] = sha
        out["anchor_source"] = SOURCE_PR_COMMENT
    return out
