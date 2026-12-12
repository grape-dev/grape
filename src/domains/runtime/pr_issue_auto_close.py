# -*- coding: utf-8 -*-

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


def _defer_close_for_downstream_sre(repo_key: str, ident: str) -> bool:
    """合入关闭前的下游 sre 守门（Issue #6543）。

    当 Issue 所在场景仍有 ``sre`` 下游节点、且该 Issue 尚未完成发布时，返回 True：
    本次不关闭 Issue，让合并事件先把 sre 派发出来，避免「sre 未派发即关单 → 交付终态
    抑制后续评论」的静默断链。场景无 sre 下游、已进入 sre/done 或已发布时返回 False，
    保持原关闭行为。判定异常按「无下游」处理，不阻断既有合法关单。
    """
    try:
        from src.api.session_store import get_issue_scene
        scene_id, _ = get_issue_scene(repo_key, f"#{str(ident).lstrip('#')}")
        if not scene_id:
            return False
        from src.domains.runtime.task_type_routing import scene_nodes
        nodes = scene_nodes(scene_id, repo_key)
        if not any(str(n.get("id") or n.get("tag") or "").strip() == "sre"
                   and n.get("enabled", True) for n in nodes):
            return False
        from src.domains.runtime.issues_center import issue_pending_release
        return issue_pending_release(repo_key, ident)
    except Exception as e:  # noqa: BLE001 - 守门失败保持原关闭行为
        log.warning(f"pr auto-close: downstream sre gate failed {repo_key}/#{ident}: {e}")
        return False


def close_pending_on_merge(repo_key: str, pr_number) -> dict:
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
        if _defer_close_for_downstream_sre(repo_key, ident):
            # 仍待 sre 发布：保留待关闭登记，等 sre 派发/发布后再由后续合入事件收口。
            _mark(repo_key, pr_num, ident, _PENDING, "downstream_sre_pending")
            result["skipped"].append(ident)
            log.info(f"pr auto-close: defer close repo={repo_key} issue=#{ident} "
                     f"reason=downstream_sre_pending")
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
