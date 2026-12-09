# -*- coding: utf-8 -*-
"""Issue #6102：pulls create「合入后自动关闭」登记 + 合入事件原子关闭。

背景：GitCode provider 把 `auto_close_issues` 翻译成原生 `close_related_issue`，
上游在 PR **创建阶段**即关闭关联 Issue（而非合入时），导致开发链路尚未完成时
Issue 提前进入终态、后续 A2A 交办被 `issue_closed` 拒绝、会话 token 无法重开。

本模块把关闭时机收敛到本仓可控的 `pull_request_merged` 事件：

1. ``register_pending_close``：建 PR 携带 ``auto_close_issues=true`` 时登记待关闭行
   （status=pending），创建阶段**不**触发关闭。
2. ``close_pending_on_merge``：``pull_request_merged`` 事件落地时按 PR 号认领 pending
   行并逐条关闭关联 Issue（认领用 status pending→closing 的原子 UPDATE，避免重复关闭）。
3. ``has_pending_close_for_issue``：A2A 生命周期门禁区分「真实收口」与「误提前关闭」。
"""

from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.owner_db import db_pair
from src.kernel.issue_ident import normalize_issue_ident

db, db_lock = db_pair("runtime")

_PENDING = "pending"
_CLOSING = "closing"
_CLOSED = "closed"
_FAILED = "failed"
# 认领后进程中断会留下 closing 行；超过该窗口视为陈旧、允许后续合入事件重试。
# 数值口径（平台待决策清单 / MR !3080 B2 占位法，policy bound 非实测最终值）：
#   _STALE_CLOSING_SECONDS=600 <undecided: 需要合入后 issue close 的真实在途时长
#     分布（p50/p99）实测来收敛（窗口过长会拖慢重试，过短会误判在途行陈旧）>
# 保留 env override，测量数据到位后收敛最终值（见 docs/issue-*/pending-values.md）。
import os  # noqa: E402 -- 数值口径注释就近放置


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_STALE_CLOSING_SECONDS = _env_int("STALE_CLOSING_SECONDS", 600)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stale_closing_before() -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=_STALE_CLOSING_SECONDS)).isoformat()


def _norm_issue_numbers(issue_numbers) -> list[str]:
    out: list[str] = []
    for n in issue_numbers or []:
        ident = normalize_issue_ident(n) if n not in (None, "") else ""
        if ident and ident not in out:
            out.append(str(ident))
    return out


def register_pending_close(repo_key: str, pr_number, issue_numbers) -> int:
    """登记 PR 合入后需自动关闭的关联 Issue（幂等覆盖）。

    返回写入的 issue 数；``pr_number`` 非法或 issue 列表为空时不做任何事。
    """
    try:
        pr_num = int(str(pr_number).strip())
    except (TypeError, ValueError):
        return 0
    if not repo_key or pr_num <= 0:
        return 0
    idents = _norm_issue_numbers(issue_numbers)
    if not idents:
        return 0
    now = _now()
    try:
        with db_lock:
            c = db.cursor()
            for ident in idents:
                # 覆盖式登记（幂等）：同 (repo, pr, issue) 重新登记回 pending。
                c.execute(
                    "DELETE FROM grape_t_pr_issue_auto_close "
                    "WHERE repo_key=? AND pr_number=? AND issue_number=?",
                    (repo_key, pr_num, ident))
                c.execute(
                    "INSERT INTO grape_t_pr_issue_auto_close "
                    "(repo_key, pr_number, issue_number, status, reason, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (repo_key, pr_num, ident, _PENDING, "", now, now))
            db.commit()
        log.info(f"pr auto-close: registered pending repo={repo_key} pr=#{pr_num} "
                 f"issues={idents}")
        return len(idents)
    except Exception as e:  # noqa: BLE001 - 登记失败不阻断建 PR
        log.warning(f"pr auto-close: register pending failed repo={repo_key} "
                    f"pr=#{pr_num}: {e}")
        return 0


def has_pending_close_for_issue(repo_key: str, issue_number) -> bool:
    """该 Issue 是否存在尚未合入执行的待关闭登记（存在=若已关闭则属提前误关）。"""
    ident = _norm_issue_numbers([issue_number])
    if not repo_key or not ident:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT 1 FROM grape_t_pr_issue_auto_close "
                "WHERE repo_key=? AND issue_number=? AND status IN (?, ?) LIMIT 1",
                (repo_key, ident[0], _PENDING, _CLOSING))
            return c.fetchone() is not None
    except Exception as e:  # noqa: BLE001 - 读失败按无登记处理（fail-open）
        log.debug(f"pr auto-close: pending probe failed {repo_key}/#{issue_number}: {e}")
        return False


def was_autoclosed_on_merge(repo_key: str, issue_number) -> bool:
    """Issue #6141：该 Issue 是否已被「PR 合入自动关闭」真实收口（reason=merged）。

    仅合入触发的自动关单返回 True；人工关闭 / 创建阶段误提前关闭不放宽，供 A2A
    生命周期门禁对「发布在途、尚未落盘」的 sre 交办做定向放行。
    """
    ident = _norm_issue_numbers([issue_number])
    if not repo_key or not ident:
        return False
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT 1 FROM grape_t_pr_issue_auto_close "
                "WHERE repo_key=? AND issue_number=? AND status=? AND reason='merged' LIMIT 1",
                (repo_key, ident[0], _CLOSED))
            return c.fetchone() is not None
    except Exception as e:  # noqa: BLE001 - 探测失败按非合入自动关单处理（fail-closed）
        log.debug(f"pr auto-close: merged-close probe failed {repo_key}/#{issue_number}: {e}")
        return False


def _client_for(repo_key: str):
    try:
        from src.domains.runtime.issues_center import _pr_vcs_client
        return _pr_vcs_client(repo_key)
    except Exception as e:  # noqa: BLE001
        log.warning(f"pr auto-close: vcs client resolve failed {repo_key}: {e}")
        return None


def _mark(repo_key: str, pr_num: int, ident: str, status: str, reason: str) -> None:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_pr_issue_auto_close SET status=?, reason=?, updated_at=? "
                "WHERE repo_key=? AND pr_number=? AND issue_number=?",
                (status, reason, _now(), repo_key, pr_num, ident))
            db.commit()
    except Exception as e:  # noqa: BLE001
        log.warning(f"pr auto-close: mark {status} failed {repo_key} pr=#{pr_num} "
                    f"issue=#{ident}: {e}")


def _claim(repo_key: str, pr_num: int, ident: str) -> bool:
    """原子认领一条待处理行（pending/failed/陈旧 closing→closing）。

    仅 pending/failed/updated_at 早于陈旧窗口的 closing 可被认领；已被其它事件
    认领且仍在进行的 closing 行返回 False，避免重复关闭。
    """
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_pr_issue_auto_close SET status=?, updated_at=? "
                "WHERE repo_key=? AND pr_number=? AND issue_number=? AND ("
                "status IN (?, ?) OR (status=? AND updated_at<?))",
                (_CLOSING, _now(), repo_key, pr_num, ident,
                 _PENDING, _FAILED, _CLOSING, _stale_closing_before()))
            claimed = c.rowcount == 1
            db.commit()
        return claimed
    except Exception as e:  # noqa: BLE001
        log.warning(f"pr auto-close: claim failed {repo_key} pr=#{pr_num} "
                    f"issue=#{ident}: {e}")
        return False


def _pending_rows(repo_key: str, pr_num: int) -> list[str]:
    """列出需本次处理的 Issue：pending + failed（幂等重试）+ 陈旧 closing（中断回收）。"""
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT issue_number FROM grape_t_pr_issue_auto_close "
                "WHERE repo_key=? AND pr_number=? AND ("
                "status IN (?, ?) OR (status=? AND updated_at<?))",
                (repo_key, pr_num, _PENDING, _FAILED, _CLOSING,
                 _stale_closing_before()))
            # 逐行 fetchone 收集；收集过程在 db_lock 内以便与认领/回写串行，
            # 行数受单个 PR 关联 Issue 数约束，扫描量有界。
            out: list[str] = []
            while True:
                row = c.fetchone()
                if not row:
                    break
                out.append(str(row[0]))
            return out
    except Exception as e:  # noqa: BLE001
        log.debug(f"pr auto-close: list retryable failed {repo_key} pr=#{pr_num}: {e}")
        return []


def close_pending_on_merge(repo_key: str, pr_number) -> dict:
    """``pull_request_merged`` 落地：认领并关闭该 PR 登记的待关闭 Issue。

    关闭走仓库 bot 凭据（与 confirm-done 同源 VcsApiClient）；已 closed 视为成功。
    合入事件重投会重试 failed 行与超过陈旧窗口的 closing 行，避免一次失败后永不关闭。
    返回汇总 ``{"closed": [...], "failed": [...], "skipped": [...]}``。
    """
    result = {"closed": [], "failed": [], "skipped": []}
    try:
        pr_num = int(str(pr_number).strip())
    except (TypeError, ValueError):
        return result
    if not repo_key or pr_num <= 0:
        return result
    idents = _pending_rows(repo_key, pr_num)
    if not idents:
        return result
    client = _client_for(repo_key)
    if client is None:
        log.warning(f"pr auto-close: no vcs client for {repo_key} pr=#{pr_num}; "
                    f"keep pending rows for retry")
        return result
    for ident in idents:
        if not _claim(repo_key, pr_num, ident):
            result["skipped"].append(ident)
            continue
        try:
            state = client.get_issue_state(ident)
        except Exception as e:  # noqa: BLE001
            state = ""
            log.warning(f"pr auto-close: get state failed {repo_key} issue=#{ident}: {e}")
        if state == "closed":
            _mark(repo_key, pr_num, ident, _CLOSED, "already_closed")
            result["closed"].append(ident)
            continue
        try:
            resp = client.close_issue(ident)
        except Exception as e:  # noqa: BLE001
            log.warning(f"pr auto-close: close failed {repo_key} issue=#{ident}: {e}")
            _mark(repo_key, pr_num, ident, _FAILED, "close_exception")
            result["failed"].append(ident)
            continue
        if isinstance(resp, dict) and "error" not in resp:
            _mark(repo_key, pr_num, ident, _CLOSED, "merged")
            result["closed"].append(ident)
        else:
            log.warning(f"pr auto-close: close rejected {repo_key} issue=#{ident} → {resp}")
            _mark(repo_key, pr_num, ident, _FAILED, "close_rejected")
            result["failed"].append(ident)
    log.info(f"pr auto-close: pr=#{pr_num} repo={repo_key} result={result}")
    return result
