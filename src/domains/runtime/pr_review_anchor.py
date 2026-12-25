"""Issue #6859：逐 (repo_key, pr_number) 的审查锚点持久化。

锚点记录「最近一次被审 head sha」，独立于任务工作区、跨会话可读。

复评读锚点的优先序由 :func:`resolve_reviewed_head` 统一：平台表 → PR ``[QA Agent]``
评论解析。前者缺失时后者补位，来源如实落进 ``anchor_source``，不静默退回首审。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from src.kernel import db_registry
from src.kernel.config import log

TABLE = "grape_t_pr_review_anchor"

# 锚点只接受完整提交 sha：短 sha 无法跨仓库可靠比对，写入侧直接拒绝。
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

ERROR_NOT_FOUND = "PR_REVIEW_ANCHOR_NOT_FOUND"
ERROR_INVALID = "PR_REVIEW_ANCHOR_INVALID"
ERROR_READ = "PR_REVIEW_ANCHOR_READ_ERROR"
ERROR_WRITE = "PR_REVIEW_ANCHOR_WRITE_ERROR"

# 来源口径：platform 表命中 / PR 评论回退 / 派发时实时解析。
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
    """PR 号归一到非负整数；缺省/非法/0 视为无 PR。"""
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
    """读取锚点；无行返回 ``None``，DB 故障抛 :class:`AnchorReadError`。"""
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
    except Exception as e:  # noqa: BLE001 - 转成可区分异常，调用方据此 fail-open
        log.warning(f"pr_review_anchor: read failed repo={repo_key} pr=#{_pr}: {e}")
        raise AnchorReadError(repo_key, _pr, str(e)) from e


def upsert_anchor(repo_key: str, pr_number, reviewed_head_sha: str, *,
                  anchor_source: str = SOURCE_PLATFORM,
                  updated_by: str = "") -> dict:
    """幂等写入锚点（唯一键 repo_key+pr_number）。

    同 `(sha, source, updated_by)` 重复写入直接返回现有行、不刷新时间戳，保证重试
    与重复派发不产生可见漂移；任一字段变化时覆盖并刷新 ``updated_at``。
    """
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
    # ON CONFLICT/DO UPDATE 由 mysql_compat 翻译为 ON DUPLICATE KEY UPDATE（双后端单一
    # DDL）；updated_at 置于 SET 首位——MySQL 自左向右求值，才能读到旧行判定幂等。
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
    except Exception as e:  # noqa: BLE001 - 写失败向上抛，调用方可决定是否降级
        log.warning(f"pr_review_anchor: upsert failed repo={repo_key} pr=#{_pr}: {e}")
        raise AnchorWriteError(repo_key, _pr, str(e)) from e
    return read_anchor(repo_key, _pr) or {
        "repo_key": repo_key, "pr_number": _pr, "reviewed_head_sha": sha,
        "anchor_source": source, "updated_by": actor, "updated_at": now,
    }


def _comment_sort_key(comment: dict) -> tuple:
    """PR 评论「最新」排序键：创建时间优先，同刻/缺字段回落数字 id。

    上游（gitcode/gitee/github）PR 评论列表不提供通用排序参数，各平台返回顺序
    不一致；依赖上游顺序取「最新」会在倒序平台静默取到最旧评论的 head。本地按
    显式键排序后才可判定最新。
    """
    ts = (comment.get("created_at") or comment.get("created_on")
          or comment.get("updated_at") or "")
    cid = comment.get("id")
    try:
        num = int(cid) if not isinstance(cid, bool) else 0
    except (TypeError, ValueError):
        num = 0
    return (str(ts), num)


def _trusted_bot_login(repo_key: str) -> str:
    """[架构守护 3.0 · #4348 A9] PR 评论回退锚点可采信的作者（bot 账号）。

    与派发链 ``BOT_USERNAME`` 同源（managed_repos.bot_username → 平台全局 bot），
    PR 评论是外部用户可控数据，凡未核对到可信 bot 身份的评论一律不采信；
    无身份可核（解析为空/异常）时整个评论回退禁用，仅用平台锚点表。
    """
    try:
        from src.domains.runtime.pipeline.event_pipeline import _resolve_bot_username
        return str(_resolve_bot_username(repo_key) or "").strip().lower()
    except Exception as e:  # noqa: BLE001 - 身份解析失败按不可信处理
        log.warning(f"pr_review_anchor: resolve trusted bot login failed "
                    f"repo={repo_key}: {e}")
        return ""


def _comment_author_login(comment: dict) -> str:
    """兼容 GitHub(``user.login``) / GitLab(``author.username``) 的评论作者。"""
    _who = comment.get("user") or comment.get("author") or {}
    return str(_who.get("login") or _who.get("username") or "").strip().lower()


def _parse_pr_comment_anchor(repo_key: str, pr_number: int) -> str:
    """从可信 bot 的 PR ``[QA Agent]`` 评论解析「被审 head」，取最新一条有效记录。"""
    if not repo_key or not pr_number:
        return ""
    # [架构守护 3.0 · #4348 A9] 评论回退先解析可信作者：任何可评论者都能伪造
    # `[QA Agent] ... <head sha>` 前缀评论抑制 QA 复审，故未核对到 bot 身份
    # 前不采信任何评论（仅用平台锚点表判已审）。
    _trusted = _trusted_bot_login(repo_key)
    if not _trusted:
        log.warning("pr_review_anchor: trusted bot login unresolved "
                    f"repo={repo_key} pr=#{pr_number}, ignore PR comment fallback")
        return ""
    try:
        from src.domains.runtime.vcs.api_client import create_client
        comments = create_client(repo_key).list_pr_comments(int(pr_number))
    except Exception as e:  # noqa: BLE001 - 读取失败按锚点缺失处理，不阻断派发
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
        # [A9] 作者不是可信 bot 的 [QA Agent] 前缀评论视为伪造，跳过
        if _comment_author_login(comment) != _trusted:
            continue
        sha = extract_sha_from_text(body)
        if sha:
            return sha
    return ""


def resolve_reviewed_head(repo_key: str, pr_number) -> dict:
    """复评锚点解析：平台表优先，缺失回退 PR ``[QA Agent]`` 评论解析。

    返回 ``{reviewed_head_sha, anchor_source, from_platform}``；平台表与评论
    回退都未给出 head 时 ``reviewed_head_sha``/``anchor_source`` 为空串，调用方
    据此判首审。
    """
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
