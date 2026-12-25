"""源 Issue 关闭后自动收口需求卡片（Issue #6020）。

背景：咨询型 Issue 经 VOD 直接答复后不进入代码交付，平台仍按「Issue 关闭是独立
事件」把卡片停在「处理中」，只能人工逐条取消。本模块提供**默认关闭**的可选开关：
当代码平台下发 ``issue_closed`` 事件，且该需求**无进行中流水线节点、无代码产物
（分支/PR）**时，自动把卡片置为「已取消」，并通过 terminal-disposition 通道留痕
触发来源与时间。

边界（与既有逻辑严格解耦）：
- 开关默认关闭 → 行为与现状完全一致；
- 开关开启但存在在跑节点或代码产物 → 跳过自动收口，继续原有流水线逻辑；
- 仅 ``active`` / ``processing`` 的「处理中」卡片可取消；``pending_review`` /
  ``failed`` / ``awaiting_input`` 属人工处置或失败待处置态，不自动收口；
- 不改变 confirm-done / cancel 人工动作语义，也不改写 terminal-disposition 的
  「载体 PR 终态折叠 Issue」逻辑，仅复用其 ``record_disposition`` 留痕通道。

幂等：以「事件唯一键」落 meta，重复事件短路；另外 ``status='cancelled'`` 本身
也是天然幂等（不可取消状态不再产生任何变更/报错）。
"""
from __future__ import annotations

import hashlib
import os
import time

from src.kernel.config import log
from src.kernel.issue_ident import native_issue_number

AUTOCLOSE_COMPLETED_REASON = "issue_closed_autoclose"
AUTOCLOSE_SOURCE = "issue_closed"
# 留痕动作对齐「已取消」语义：terminal-disposition 的 ``close`` 专指
# confirm_issue_done 收敛关闭，此处卡片被置 cancelled，不能复用 ``close`` 口径。
DISPOSITION_ACTION = "auto_cancel"
# 仅「处理中」僵尸卡片可自动取消；pending_review / failed / awaiting_input
# 属人工处置或失败待处置态，不在本开关意图内（复用 RESUMABLE 会越权取消）。
CANCELLABLE_ISSUE_STATUSES = ("active", "processing")

_SWITCH_PREFIX = "issue-closed-autoclose:switch"
_HANDLED_PREFIX = "issue-closed-autoclose:handled"

def _meta_get(key: str) -> str:
    try:
        from src.domains.mgmt.public import get_meta_value
        return str(get_meta_value(key) or "").strip()
    except Exception as e:  # noqa: BLE001 - 读配置失败按未配置（默认关闭）
        log.warning(f"issue-closed-autoclose: get meta failed {key}: {e}")
        return ""


def _meta_set(key: str, value: str) -> None:
    """写入并回读自检：底层 set_meta_value 吞异常只告警，必须主动确认已落库。"""
    from src.domains.mgmt.public import get_meta_value, set_meta_value
    set_meta_value(key, value)
    if str(get_meta_value(key) or "").strip() != str(value).strip():
        raise RuntimeError(f"issue-closed-autoclose: meta write not persisted ({key})")


def get_repo_switch(repo_key: str):
    """仓库级开关；未显式配置返回 None。"""
    from src.domains.runtime import meta_switch
    return meta_switch.get_repo(_SWITCH_PREFIX, repo_key)


def set_repo_switch(repo_key: str, enabled: bool) -> None:
    from src.domains.runtime import meta_switch
    meta_switch.set_repo(_SWITCH_PREFIX, repo_key, enabled)


def get_scene_switch(scene_id: str):
    """场景级开关；未显式配置返回 None。"""
    from src.domains.runtime import meta_switch
    return meta_switch.get_scene(_SWITCH_PREFIX, scene_id)


def set_scene_switch(scene_id: str, enabled: bool) -> None:
    from src.domains.runtime import meta_switch
    meta_switch.set_scene(_SWITCH_PREFIX, scene_id, enabled)


def is_enabled(repo_key: str, scene_id: str = "") -> bool:
    """开关解析：仓库级优先 → 场景级 → 默认关闭。"""
    from src.domains.runtime import meta_switch
    return meta_switch.is_enabled(_SWITCH_PREFIX, repo_key, scene_id, default=False)


def event_unique_key(repo_key: str, issue_number, evt=None) -> str:
    """事件唯一键：优先取平台事件时间戳，缺失时退化到仓库+单号。"""
    payload = (evt or {}).get("payload", {}) or {}
    oa = payload.get("object_attributes", {}) or {}
    marker = (oa.get("updated_at") or oa.get("closed_at") or payload.get("created_at")
              or (evt or {}).get("id") or payload.get("id") or "")
    raw = f"{AUTOCLOSE_SOURCE}|{repo_key}|{native_issue_number(issue_number)}|{marker}"
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:32]


def was_handled(repo_key: str, issue_number, event_key: str) -> bool:
    if not event_key:
        return False
    raw = _meta_get(f"{_HANDLED_PREFIX}:{repo_key}:{native_issue_number(issue_number)}")
    return raw == event_key


def mark_handled(repo_key: str, issue_number, event_key: str) -> None:
    if not event_key:
        return
    try:
        _meta_set(f"{_HANDLED_PREFIX}:{repo_key}:{native_issue_number(issue_number)}", event_key)
    except Exception as e:  # noqa: BLE001
        log.warning(f"issue-closed-autoclose: mark handled failed "
                    f"{repo_key}/#{issue_number}: {e}")


def _issue_variants(issue_number) -> tuple:
    _num = str(native_issue_number(issue_number) or "").strip()
    if not _num:
        return ()
    return (f"#{_num}", _num)


def has_active_pipeline_nodes(repo_key: str, issue_number) -> bool:
    """是否存在进行中的流水线节点（agent_tasks 活跃态）。读失败按「存在」保守跳过。"""
    from src.kernel.task_states import ACTIVE_TASK_STATUSES
    _variants = _issue_variants(issue_number)
    if not _variants:
        return False
    _ph = ",".join("?" for _ in ACTIVE_TASK_STATUSES)
    _ip = ",".join("?" for _ in _variants)
    try:
        from src.kernel.owner_db import db_pair
        db, lock = db_pair("runtime")
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT 1 FROM agent_tasks WHERE repo_key=? AND issue_id IN ({_ip}) "
                f"AND status IN ({_ph}) LIMIT 1",
                (repo_key, *_variants, *ACTIVE_TASK_STATUSES))
            return c.fetchone() is not None
    except Exception as e:  # noqa: BLE001 - 判定失败保守视为存在，绝不误收口
        log.warning(f"issue-closed-autoclose: active node query failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return True


def _text_mentions_issue_ref(text, issue_num) -> bool:
    """任意文本（push 事件 payload/title 等）是否引用了该 Issue 的分支。

    与分支探针共用同一编号边界：``issue-{N}`` 后紧跟数字视为其它 Issue
    （``issue-6`` 不得命中 ``issue-6020`` / ``issue-61``），其余视为引用
    （``issue-{N}`` 结束、``-<desc>``、引号/空白等 payload 终止符）。
    """
    if not text:
        return False
    import re
    return re.search(r"issue-" + re.escape(str(issue_num)) + r"(?!\d)", str(text)) is not None


def _has_local_artifact(repo_key: str, issue_number) -> bool:
    """本地台账证据：该需求有 PR 族事件或引用了本 Issue 分支的 push 事件。"""
    _variants = _issue_variants(issue_number)
    if not _variants:
        return False
    _num = str(native_issue_number(issue_number) or "").strip()
    _ip = ",".join("?" for _ in _variants)
    try:
        from src.kernel.owner_db import db_pair
        db, lock = db_pair("runtime")
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT 1 FROM events WHERE repo_key=? AND issue_id IN ({_ip}) "
                f"AND (event_type LIKE 'pull_request%' OR event_type='note_hook_pr') LIMIT 1",
                (repo_key, *_variants))
            if c.fetchone() is not None:
                return True
            # SQL LIKE 只做候选粗筛，编号边界在 Python 侧按与分支探针一致的
            # ``issue-{N}(?!\\d)`` 判定，避免 ``issue-6`` 命中 ``issue-6020``。
            c.execute(
                "SELECT payload, title FROM events WHERE repo_key=? "
                "AND event_type='push' AND (payload LIKE ? OR title LIKE ?)",
                (repo_key, f"%issue-{_num}%", f"%issue-{_num}%"))
            for payload, title in c.fetchall():
                if (_text_mentions_issue_ref(payload, _num)
                        or _text_mentions_issue_ref(title, _num)):
                    return True
            return False
    except Exception as e:  # noqa: BLE001 - 读失败保守视为已有产物
        log.warning(f"issue-closed-autoclose: local artifact query failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return True


def _branch_matches_issue(ref, issue_num) -> bool:
    """分支/PR 源分支是否属于该 Issue：``<前缀>/issue-{N}(-<desc>)``。

    CONTRIBUTING §2.2 约定分支名为 ``<前缀>/<issue 号>-<简短描述>``，前缀不限于
    ``feat``（仓库实际存在 ``fix/issue-3469-...`` 等），因此只看末段是否以
    ``issue-{N}`` 开头；再用 ``-`` 边界避免 ``issue-1`` 误命中 ``issue-10``。
    """
    _ref = str(ref or "").strip()
    if not _ref:
        return False
    _segment = _ref.rsplit("/", 1)[-1]
    _base = f"issue-{issue_num}"
    return _segment == _base or _segment.startswith(_base + "-")


def _pr_source_branch(pr) -> str:
    """PR/MR 源分支：兼容 github/gitcode ``head.ref`` 与 gitlab ``source_branch``。"""
    if not isinstance(pr, dict):
        return ""
    _head = pr.get("head")
    if isinstance(_head, dict):
        return str(_head.get("ref") or _head.get("label") or "")
    if isinstance(_head, str):
        return _head
    return str(pr.get("source_branch") or "")


def _vcs_branch_or_pr_exists(repo_key: str, issue_number):
    """VCS 侧分支/PR 探针。返回 True/False；无法判定返回 None（保守跳过）。

    分支按 ``feat/issue-{N}(-desc)`` 前缀匹配；PR/MR 按源分支前缀关联 Issue
    （不依赖平台 ``head=`` 精确过滤，兼容 GitLab 只能列 ``merge_requests`` 的方言，
    也覆盖「PR 已合并、源分支已删除」而分支探针查不到的情形）。
    无 bot token / 查询异常 / 列表被截断且未命中 → None。
    """
    _num = str(native_issue_number(issue_number) or "").strip()
    if not _num:
        return None
    try:
        from src.domains.runtime.issues_center import _pr_vcs_client
        client = _pr_vcs_client(repo_key)
        if client is None:
            return None
        # 分支列表失败不直接下结论：仍继续查 PR/MR（合并后源分支被删是常态）。
        try:
            branches, truncated = client.list_branches(max_pages=5, with_truncation=True)
        except Exception:
            branches, truncated = [], True
        for b in branches or []:
            if isinstance(b, dict) and _branch_matches_issue(b.get("name"), _num):
                return True
        # 全量列 PR/MR 后在本地按源分支前缀过滤（gitlab 走 merge_requests）。
        prs = client.list_prs(state="all")
        if isinstance(prs, dict) and prs.get("error"):
            return None
        for pr in prs or []:
            if _branch_matches_issue(_pr_source_branch(pr), _num):
                return True
        if truncated:
            return None
        return False
    except Exception as e:  # noqa: BLE001
        log.warning(f"issue-closed-autoclose: vcs artifact probe failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return None


def has_code_artifacts(repo_key: str, issue_number) -> bool:
    """是否存在代码产物（分支/PR）。无法判定一律按「有」保守跳过收口。"""
    if _has_local_artifact(repo_key, issue_number):
        return True
    probe = _vcs_branch_or_pr_exists(repo_key, issue_number)
    if probe is None:
        return True
    return bool(probe)


def _issue_status(repo_key: str, issue_number):
    from src.kernel.owner_db import db_pair
    db, lock = db_pair("runtime")
    _num = native_issue_number(issue_number)
    with lock:
        c = db.cursor()
        c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=?",
                  (repo_key, _num))
        row = c.fetchone()
    return (row[0] or "") if row else ""


def check_eligibility(repo_key: str, issue_number):
    """收口资格：无在跑节点且无代码产物，且卡片仍处于可取消状态。

    返回 ``(eligible: bool, reason: str)``。
    """
    _status = _issue_status(repo_key, issue_number)
    if not _status:
        return False, "card_missing"
    if _status not in CANCELLABLE_ISSUE_STATUSES:
        return False, f"status_{_status}"
    if has_active_pipeline_nodes(repo_key, issue_number):
        return False, "active_pipeline_node"
    if has_code_artifacts(repo_key, issue_number):
        return False, "code_artifact"
    return True, "eligible"


def _resolve_scene_id(repo_key: str, issue_number) -> str:
    try:
        from src.api.session_store import get_issue_scene
        scene_id, _uid = get_issue_scene(repo_key, f"#{native_issue_number(issue_number)}")
        return scene_id or ""
    except Exception as e:  # noqa: BLE001
        log.warning(f"issue-closed-autoclose: resolve scene failed "
                    f"{repo_key}/#{issue_number}: {e}")
        return ""


def _cancel_card(repo_key: str, issue_number, event_key: str) -> int:
    """把卡片置「已取消」并留痕；返回受影响行数（幂等）。

    与 ``issues_center.cancel_issue_rows`` 形态相近但**故意不共用**：人工取消走
    ``RESUMABLE_ISSUE_STATUSES``（含 pending_review/failed/awaiting_input），本开关
    只允许取消 ``active``/``processing`` 的「处理中」僵尸卡片，状态集合不同，且需
    写 ``AUTOCLOSE_COMPLETED_REASON`` 专用原因，参数化共用会把两组语义耦合。
    """
    from src.kernel.owner_db import db_pair
    _num = native_issue_number(issue_number)
    _ph = ",".join("?" for _ in CANCELLABLE_ISSUE_STATUSES)
    db, lock = db_pair("runtime")
    with lock:
        c = db.cursor()
        c.execute(
            "UPDATE issue SET status='cancelled', completed_reason=?, "
            "completed_at=datetime('now') WHERE repo_key=? AND issue_number=? "
            f"AND status IN ({_ph})",
            (AUTOCLOSE_COMPLETED_REASON, repo_key, _num, *CANCELLABLE_ISSUE_STATUSES))
        affected = c.rowcount or 0
        db.commit()
    if not affected:
        return 0
    try:
        from src.api.terminal_disposition import record_disposition
        record_disposition(repo_key, _num, DISPOSITION_ACTION, {
            "source": AUTOCLOSE_SOURCE,
            "event_key": event_key,
            "triggered_at": int(time.time()),
            "reason": AUTOCLOSE_COMPLETED_REASON,
        })
    except Exception as e:  # noqa: BLE001 - 留痕失败不回滚收口，仅告警
        log.warning(f"issue-closed-autoclose: record disposition failed "
                    f"{repo_key}/#{_num}: {e}")
    log.info(f"issue-closed-autoclose: {repo_key}/#{_num} cancelled "
             f"(source={AUTOCLOSE_SOURCE}, event_key={event_key}, rows={affected})")
    return affected


def handle_issue_closed_event(repo_key: str, issue_number, evt=None) -> dict:
    """处理 issue_closed：开关开启且满足资格时自动收口。

    返回值字段：
    - ``enabled`` 开关是否开启；
    - ``applied`` 本次是否真实执行了收口；
    - ``skip_existing_close`` 是否跳过既有 ``close_issue_tasks``（已收口/重复事件）；
    - ``reason`` 结果原因。
    """
    _num = native_issue_number(issue_number)
    if not _num:
        return {"enabled": False, "applied": False,
                "skip_existing_close": False, "reason": "invalid_issue"}
    scene_id = _resolve_scene_id(repo_key, _num)
    if not is_enabled(repo_key, scene_id):
        return {"enabled": False, "applied": False,
                "skip_existing_close": False, "reason": "switch_off"}
    event_key = event_unique_key(repo_key, _num, evt)
    if was_handled(repo_key, _num, event_key):
        log.info(f"issue-closed-autoclose: duplicate event short-circuited "
                 f"{repo_key}/#{_num} key={event_key}")
        return {"enabled": True, "applied": False,
                "skip_existing_close": True, "reason": "duplicate"}
    eligible, reason = check_eligibility(repo_key, _num)
    if not eligible:
        log.info(f"issue-closed-autoclose: skip {repo_key}/#{_num} reason={reason}")
        return {"enabled": True, "applied": False,
                "skip_existing_close": False, "reason": reason}
    affected = _cancel_card(repo_key, _num, event_key)
    if affected:
        mark_handled(repo_key, _num, event_key)
        return {"enabled": True, "applied": True,
                "skip_existing_close": True, "reason": "cancelled"}
    # 并发下已被别的路径收口 → 同样短路既有 close_issue_tasks。
    return {"enabled": True, "applied": False,
            "skip_existing_close": True, "reason": "no_change"}


# ===================== 交付判定（已合入基线祖先）=====================
# 「已交付」判定：命中该 Issue 的 merged PR，且其 merge commit 已是目标基线的祖先。
# 查询按 Issue 单次拉取全状态 PR（有界），供 patrol 与 watchdog 复用。

DELIVERY_STATUS_DELIVERED = "delivered"
DELIVERY_STATUS_PENDING_LANDING = "pending_landing"
DELIVERY_STATUS_NOT_DELIVERED = "not_delivered"
DELIVERY_STATUS_UNKNOWN = "unknown"

_MERGE_COMMIT_KEYS = ("merge_commit_sha", "merge_commit", "merge_sha", "merged_sha")


def resolve_delivery_baseline_branch(repo_key: str, issue_number,
                                     explicit: str = "", payload=None) -> str:
    """交付基线分支：显式值 / payload 字段优先，回退场景工作分支，再回退环境变量。

    ``payload`` 为 dict 时识别 ``baseline_branch`` / ``work_branch`` /
    ``base_branch``；场景/环境读取失败按空串回退，不阻断调用方的交付判定。
    """
    baseline = str(explicit or "").strip()
    if not baseline and isinstance(payload, dict):
        for key in ("baseline_branch", "work_branch", "base_branch"):
            baseline = str(payload.get(key) or "").strip()
            if baseline:
                break
    if baseline:
        return baseline
    try:
        from src.api.session_store import get_scene_work_branch
        raw = get_scene_work_branch(repo_key, issue_id=str(issue_number))
        if raw:
            return raw
    except Exception as e:  # noqa: BLE001 - 读取失败回退环境变量
        log.debug(f"issue-closed-autoclose: resolve baseline branch failed "
                  f"repo={repo_key} issue=#{issue_number}: {e}")
    return str(os.environ.get("GRAPE_WORK_BRANCH") or "").strip()


def _pr_state(pr) -> str:
    """PR 状态归一：merged / closed / open / 其它（兼容各平台字段形态）。"""
    if not isinstance(pr, dict):
        return ""
    raw = str(pr.get("state") or "").strip().lower()
    if pr.get("merged") or pr.get("merged_at") or raw in ("merged", "merge"):
        return "merged"
    if raw in ("closed", "close"):
        return "closed"
    if raw in ("open", "opened"):
        return "open"
    return raw


def _pr_merge_commit(pr) -> str:
    """取 PR 的 merge commit sha；缺失时依次回退 diff_refs.head_sha、head.sha。"""
    if not isinstance(pr, dict):
        return ""
    for key in _MERGE_COMMIT_KEYS:
        raw = pr.get(key)
        if isinstance(raw, dict):
            raw = raw.get("sha") or raw.get("id") or ""
        sha = str(raw or "").strip()
        if sha:
            return sha
    diff_refs = pr.get("diff_refs")
    if isinstance(diff_refs, dict):
        sha = str(diff_refs.get("head_sha") or "").strip()
        if sha:
            return sha
    head = pr.get("head")
    if isinstance(head, dict):
        sha = str(head.get("sha") or "").strip()
        if sha:
            return sha
    return ""


def _pr_title(pr) -> str:
    if not isinstance(pr, dict):
        return ""
    return str(pr.get("title") or pr.get("name") or "")


def _is_merge_commit_ancestor_of_baseline(merge_sha: str, baseline_branch: str,
                                          repo_key: str = "",
                                          repo_dir: str = "") -> bool | None:
    """merge commit 是否为基线祖先（``git merge-base --is-ancestor``）。

    True/False/None 三态：None = 无法判定（无基线/非 git 仓库/对象缺失），
    调用方按「待落地」保守处理，不误判为已交付也不误判未交付。
    """
    merge_sha = str(merge_sha or "").strip()
    baseline = str(baseline_branch or "").strip()
    if not merge_sha or not baseline:
        return None
    if not repo_dir:
        from src.kernel.repo_key import workspace_repo_dir
        repo_dir = workspace_repo_dir(repo_key)
    if not repo_dir:
        return None
    try:
        from src.domains.runtime.engine.branch_guard import _ancestor_relation
    except Exception as e:  # noqa: BLE001 - 依赖不可用按无法判定
        log.warning(f"issue-closed-autoclose: ancestor helper unavailable: {e}")
        return None
    candidates = [baseline]
    if not baseline.startswith("refs/"):
        candidates.append(f"origin/{baseline}")
        candidates.append(f"refs/remotes/origin/{baseline}")
    for ref in candidates:
        try:
            res = _ancestor_relation(merge_sha, ref, repo_dir,
                                     repo_key=repo_key, target=baseline)
        except Exception as e:  # noqa: BLE001
            log.warning(f"issue-closed-autoclose: merge-base check failed "
                        f"{merge_sha[:12]}..{ref}: {e}")
            continue
        if res is True:
            return True
        if res is False and ref == candidates[-1]:
            return False
    return None


def classify_issue_delivery(repo_key: str, issue_number, baseline_branch: str = "",
                            repo_dir: str = "", prs: list | None = None) -> dict:
    """判定 Issue 关联 PR 的交付状态。

    返回 ``{"status": ..., "reason": ..., "prs": [...]}``：

    - ``delivered``：命中 merged PR 且 merge commit 在基线祖先链；
    - ``pending_landing``：命中 merged PR 但未落地基线（含祖先无法判定）；
    - ``not_delivered``：仅 open / closed 未合入（照常补）；
    - ``unknown``：查询失败 / 无客户端 / 编号非法（保守不据此判未交付）。

    匹配口径：分支名 ``<前缀>/issue-{N}`` 为强信号，标题引用 ``issue-{N}`` 为弱
    信号；一次 ``list_prs(state="all")`` 拉全，避免逐状态枚举造成 N+1。
    """
    _num = str(native_issue_number(issue_number) or "").strip()
    if not _num:
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "invalid_issue", "prs": []}
    if not repo_dir:
        from src.kernel.repo_key import workspace_repo_dir
        repo_dir = workspace_repo_dir(repo_key)
    if prs is None:
        try:
            from src.domains.runtime.issues_center import _pr_vcs_client
            client = _pr_vcs_client(repo_key)
        except Exception as e:  # noqa: BLE001
            log.warning(f"issue-closed-autoclose: delivery client failed "
                        f"{repo_key}/#{_num}: {e}")
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "client_error", "prs": []}
        if client is None:
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "no_client", "prs": []}
        try:
            prs = client.list_prs(state="all")
        except Exception as e:  # noqa: BLE001
            log.warning(f"issue-closed-autoclose: delivery pr query failed "
                        f"{repo_key}/#{_num}: {e}")
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "query_error", "prs": []}
        if isinstance(prs, dict) and prs.get("error"):
            return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "query_error", "prs": []}
    if isinstance(prs, dict) and prs.get("error"):
        return {"status": DELIVERY_STATUS_UNKNOWN, "reason": "query_error", "prs": []}

    matched = []
    for pr in prs or []:
        if not isinstance(pr, dict):
            continue
        if (_branch_matches_issue(_pr_source_branch(pr), _num)
                or _text_mentions_issue_ref(_pr_title(pr), _num)):
            matched.append(pr)
    if not matched:
        return {"status": DELIVERY_STATUS_NOT_DELIVERED, "reason": "no_pr", "prs": []}

    merged = [p for p in matched if _pr_state(p) == "merged"]
    if not merged:
        return {"status": DELIVERY_STATUS_NOT_DELIVERED, "reason": "no_merged_pr",
                "prs": matched}

    landed = False
    pending = False
    unverifiable = False
    for pr in merged:
        anc = _is_merge_commit_ancestor_of_baseline(
            _pr_merge_commit(pr), baseline_branch, repo_key, repo_dir)
        if anc is True:
            landed = True
        elif anc is False:
            pending = True
        else:
            unverifiable = True
    if landed:
        return {"status": DELIVERY_STATUS_DELIVERED, "reason": "merged_in_baseline",
                "prs": merged}
    if pending or unverifiable:
        return {"status": DELIVERY_STATUS_PENDING_LANDING,
                "reason": "merged_not_in_baseline", "prs": merged}
    return {"status": DELIVERY_STATUS_NOT_DELIVERED, "reason": "no_merged_pr",
            "prs": matched}
