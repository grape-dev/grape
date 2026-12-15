# -*- coding: utf-8 -*-
"""sre 收尾节点对「Issue 已关闭」的派发豁免。

sre 的输入是「PR 合入」这件事本身，不是「Issue 还开着」。平台在合入时会把关联
Issue 自动关闭，关闭后的卡片在阶段矩阵里没有路由目标，A2A 入口也按 issue_closed
拒发——发布棒因此永远到不了。本模块把「交付已发生」这一事实折算成可复用的放行
判据，供事件管线与 A2A 入口共用，避免每个入口各写一份。

## 放行的条件（缺一不可）

- 开关打开（默认打开；仓库级/场景级可关，用于单仓回滚）；
- 目标节点是 sre，且该 Issue 当前场景的有效派发目标里确实有 sre；
- 该 Issue 没有任何 sre 事件或活跃 sre 任务（合入重投、agent 重试不重复部署）；
- 平台卡不是人工终态的：`cancelled` 与 `user_cancelled` / `user_confirmed` /
  `admin_confirmed` 一律不放行，人的决定不被自动化复活；
- 阶段落在「代码已落地、阶段已无路由」的范围：`qa`（合入视同审核通过）与
  `pending_review`（合入关单后的落点），以及 **不活跃的** `coding`（阶段没推进、
  编码任务未在跑）；`sre` / `done` 已到发布态，由「还没发布」判据拦下，不重复派发；
- 除「本次就是合入事件」外，必须有真实合入证据（events 里有
  `pull_request_merged`），防止「人关掉的单被 agent 随手甩给发布」。

## 边界

- 只对 sre 生效；vod / issue / coding（在跑时）/ qa 的关闭态语义不变。
- 短链场景（没有 sre 节点）由场景节点判据拦住，不会空跑。
- 远端 Issue 保持关闭，不重开、不回写；只把平台卡内部状态复位成
  `processing / stage=sre`，让发布节点能跑，跑完按末节点照常收口。
"""
from __future__ import annotations

from src.kernel.config import log

SWITCH_PREFIX = "sre-merge-exempt:switch"
_OK = "ok"

# 人工终态：这些 completed_reason 说明「关单是人的决定」，不得被发布豁免复活。
_HUMAN_TERMINAL_REASONS = frozenset({
    "user_cancelled", "user_confirmed", "admin_confirmed",
})

# 允许从这些状态复位回 processing（sre 需要一张「在跑」的卡）。
_RESUMABLE_STATUSES = ("pending_review", "active", "failed", "processing")

# 放行范围：代码已落地、阶段矩阵对该阶段无路由目标的落点。
# qa / pending_review 直接放行；coding 只在阶段不活跃时放行——status=processing
# 说明编码任务可能仍在跑，派 sre 会与它并发改同一分支。
# sre / done 交给 issue_pending_release 判「还没发布」，已到发布态一律不放行。
# issue / vod 表示平台还没走到编码，合入证据多为关联误命中。
_EXEMPT_STAGES = frozenset({"qa", "pending_review"})
_EXEMPT_INACTIVE_STAGES = frozenset({"coding"})
_INACTIVE_STATUSES = frozenset({"pending_review"})

# ---------------------------------------------------------------------------
# 开关（仓库级 > 场景级 > 默认打开）
# ---------------------------------------------------------------------------

def is_enabled(repo_key: str, scene_id: str = "") -> bool:
    """开关解析：仓库级优先 → 场景级 → 默认打开（缺陷修复，缺省即生效）。"""
    from src.domains.runtime import meta_switch
    return meta_switch.is_enabled(SWITCH_PREFIX, repo_key, scene_id, default=True)


# ---------------------------------------------------------------------------
# 读侧（测试可 monkeypatch 这四个函数）
# ---------------------------------------------------------------------------

def _read_lifecycle(repo_key: str, issue_number) -> tuple:
    """返回 ``(status, completed_reason, stage, owner_agent)``。

    无该行返回 ``(None, "", "", "")``；读失败返回 ``("", "", "", "")``
    （不可判定，不豁免）。
    """
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.kernel.db_registry import cursor_for
        _num = native_issue_number(issue_number)
        if not _num:
            return None, "", "", ""
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT status, completed_reason, stage, owner_agent FROM issue "
                "WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, _num))
            row = c.fetchone()
        if not row:
            return None, "", "", ""
        return (str(row[0] or "").strip().lower(),
                str(row[1] or "").strip().lower(),
                str(row[2] or "").strip().lower(),
                str(row[3] or "").strip().lower())
    except Exception as exc:  # noqa: BLE001 - 读失败按不可判定处理，不放行
        log.warning(f"sre-merge-exempt: lifecycle read failed {repo_key}: {exc}")
        return "", "", "", ""


def _read_sre_activity(repo_key: str, issue_number) -> bool:
    """该 Issue 是否**曾派发过** sre：任何状态的 sre 事件，或 queued/dispatched/
    running/completed 的 sre 任务。是否已发布另行由 issue_pending_release 判定，
    这里只回答「有没有跑过」。读失败按「有」保守处理。"""
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.kernel.db_registry import cursor_for
        _num = native_issue_number(issue_number)
        if not _num:
            return True
        variants = (f"#{_num}", str(_num))
        ph = ",".join("?" for _ in variants)
        with cursor_for("runtime") as c:
            c.execute(
                f"SELECT 1 FROM events WHERE repo_key=? AND issue_id IN ({ph}) "
                "AND agent_type='sre' LIMIT 1", (repo_key, *variants))
            if c.fetchone():
                return True
            c.execute(
                f"SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id IN ({ph}) "
                "AND agent_type='sre' AND status IN "
                "('queued','dispatched','running','completed') LIMIT 1",
                (repo_key, *variants))
            return c.fetchone() is not None
    except Exception as exc:  # noqa: BLE001 - 判定失败按已有活动处理（不豁免）
        log.warning(f"sre-merge-exempt: sre activity read failed {repo_key}: {exc}")
        return True


def _read_merge_evidence(repo_key: str, issue_number) -> bool:
    """events 里是否存在该 Issue 的真实 ``pull_request_merged``（合入证据）。"""
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.kernel.db_registry import cursor_for
        _num = native_issue_number(issue_number)
        if not _num:
            return False
        variants = (f"#{_num}", str(_num))
        ph = ",".join("?" for _ in variants)
        with cursor_for("runtime") as c:
            c.execute(
                f"SELECT 1 FROM events WHERE repo_key=? AND issue_id IN ({ph}) "
                "AND event_type='pull_request_merged' LIMIT 1", (repo_key, *variants))
            return c.fetchone() is not None
    except Exception as exc:  # noqa: BLE001 - 证据读失败按无证据（不豁免）
        log.warning(f"sre-merge-exempt: merge evidence read failed {repo_key}: {exc}")
        return False


def _close_is_merge_driven(repo_key: str, issue_number, status: str,
                           stage: str, owner: str) -> bool:
    """卡片已是「关闭形态」时，关闭必须来自合入自动关单；人工关单不放行。

    关闭形态 = 平台关单回流写下的 ``status=completed`` / ``owner_agent=issue_closed``
    或阶段落到 ``done``。这三者与人工在 VCS 或平台上直接关单同形，区别只在关单来源：
    ``grape_t_pr_issue_auto_close`` 里 ``reason=merged`` 的记录才代表合入触发。
    """
    closed_like = status == "completed" or owner == "issue_closed" or stage == "done"
    if not closed_like:
        return True
    try:
        from src.domains.runtime.pr_issue_auto_close import was_autoclosed_on_merge
        return bool(was_autoclosed_on_merge(repo_key, issue_number))
    except Exception as exc:  # noqa: BLE001 - 探测失败按人工关单处理（不放行）
        log.warning(f"sre-merge-exempt: merged-close probe failed {repo_key}: {exc}")
        return False


def _release_pending(repo_key: str, issue_number) -> bool:
    """发布是否仍未落盘（阶段未到 sre/done、无发布结果、无 sre 验收）。"""
    try:
        from src.domains.runtime.issues_center import issue_pending_release
        return bool(issue_pending_release(repo_key, issue_number))
    except Exception as exc:  # noqa: BLE001 - 判定失败按「已发布」处理（不重复派发）
        log.warning(f"sre-merge-exempt: release-pending probe failed {repo_key}: {exc}")
        return False


def _scene_has_sre(repo_key: str, issue_number) -> bool:
    """当前 Issue 场景的有效派发目标里是否有 sre（与 3.4 scene-node 校验同源）。"""
    try:
        from src.domains.runtime.routes.webhook import _scene_node_check
        from src.kernel.issue_ident import native_issue_number
        # _scene_node_check 自己会补 "#"：这里必须传裸号，否则拼出 "##N" 退回默认场景
        _num = native_issue_number(issue_number)
        if not _num:
            return False
        return bool(_scene_node_check(repo_key, _num, "sre").get("in_scene"))
    except Exception as exc:  # noqa: BLE001 - 解析失败按无 sre 节点（不豁免）
        log.warning(f"sre-merge-exempt: scene sre node check failed {repo_key}: {exc}")
        return False


def _resolve_scene_id(repo_key: str, issue_number) -> str:
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.api.session_store import get_issue_scene
        _num = native_issue_number(issue_number)
        if not _num:
            return ""
        scene_id, _uid = get_issue_scene(repo_key, f"#{_num}")
        return scene_id or ""
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# 判据
# ---------------------------------------------------------------------------

def allow_sre_after_close(repo_key: str, issue_number, *,
                          require_merge: bool = True,
                          scene_id: str = "") -> tuple:
    """关闭态下是否允许派发 sre。返回 ``(allowed, reason)``。

    ``require_merge=True``：A2A 显式交办路径——必须有真实合入证据，防止
    「人关掉的单被 agent 随手甩给发布」；合入事件自身即证据，传 ``False``。
    ``require_merge=False``：调用方就是 merge 事件本身（事件尚未落库）。
    """
    if not repo_key or not issue_number:
        return False, "no_issue"
    _scene = scene_id or _resolve_scene_id(repo_key, issue_number)
    if not is_enabled(repo_key, _scene):
        return False, "switch_off"
    status, reason, stage, owner = _read_lifecycle(repo_key, issue_number)
    if status is None:
        return False, "no_issue_row"
    if status == "":
        return False, "lifecycle_unreadable"
    if status == "cancelled":
        return False, "cancelled"
    if reason in _HUMAN_TERMINAL_REASONS:
        return False, f"human_terminal:{reason}"
    if not _close_is_merge_driven(repo_key, issue_number, status, stage, owner):
        return False, "closed_by_human"
    if _read_sre_activity(repo_key, issue_number):
        return False, "sre_already_ran"
    if not _release_pending(repo_key, issue_number):
        return False, "release_done"
    if stage not in _EXEMPT_STAGES:
        if not (stage in _EXEMPT_INACTIVE_STAGES and status in _INACTIVE_STATUSES):
            return False, f"stage_not_exempt:{stage or 'empty'}"
    if require_merge and not _read_merge_evidence(repo_key, issue_number):
        return False, "no_merge_evidence"
    if not _scene_has_sre(repo_key, issue_number):
        return False, "no_sre_node"
    return True, _OK


def resume_card_for_sre(repo_key: str, issue_number) -> bool:
    """把平台卡复位成「在跑 sre」：status=processing + stage/owner=sre（幂等）。

    远端 Issue 保持关闭，不重开；只动平台卡内部状态。复用
    ``_resume_issue_rows``（状态迁移单一事实源，同锁同事务写 status+stage），
    不走 ``_resume_issue_waiting``——后者对「PR merged + Issue closed」的交付终态
    直接短路返回 False，正是本豁免要越过的守卫。
    """
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.domains.runtime.issues_center import _resume_issue_rows
        _num = native_issue_number(issue_number)
        if not _num:
            return False
        changed, _prev_stage, _prev_owner = _resume_issue_rows(
            repo_key, int(_num), _RESUMABLE_STATUSES,
            new_stage="sre", new_owner="sre")
        if not changed:
            # 状态不在可恢复集合（awaiting_input 等有业务含义的状态）：只推进阶段，
            # 状态保持原值，让该状态继续表达它自己的语义。
            from src.api.session_store import set_issue_stage
            set_issue_stage(repo_key, f"#{_num}", "sre", "sre")
            log.info(f"sre-merge-exempt: stage advanced only, status untouched "
                     f"repo={repo_key} issue=#{_num} stage={_prev_stage or '?'}")
            return True
        log.info(f"sre-merge-exempt: card resumed to processing/sre "
                 f"repo={repo_key} issue=#{_num}")
        return True
    except Exception as exc:  # noqa: BLE001 - 复位失败只告警，派发仍继续
        log.warning(f"sre-merge-exempt: resume card failed {repo_key}: {exc}")
        # 兜底（Issue #1599 幽灵审核点）：恢复路径失败时卡片会停在 pending_review，
        # 而紧接着的 stage 推进只写 stage/owner、不动 status——运维会看到
        # 「待审核」却已有 sre 在跑。这里只补 status=processing，stage 交给下游推进。
        try:
            from src.kernel.issue_ident import native_issue_number as _n
            from src.api.session_store import _sync_issue_fields
            _n2 = _n(issue_number)
            if _n2:
                _sync_issue_fields(repo_key, f"#{int(_n2)}", {"status": "processing"})
                log.warning(f"sre-merge-exempt: status fallback to processing "
                            f"repo={repo_key} issue=#{_n2}")
        except Exception as exc2:  # noqa: BLE001
            log.warning(f"sre-merge-exempt: status fallback failed {repo_key}: {exc2}")
        return False
