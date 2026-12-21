"""派发卡片的「目标 base sha」快照、失配判定与 sha 等值单一实现（Issue #5514）。

背景：派发（变基）卡片此前只带目标分支名，下游 non_ff/conflict 校验每次都以
分支**实时 tip** 为基准。基线在 rebase 落地后约 20 分钟内再次前进，已通过的
校验就会重新变成 ``non_ff_passed=false`` / ``conflict_passed=false``，形成
「rebase → 失效 → 再 rebase」的无效循环。

本模块把「派发当刻的目标分支 tip」固化成卡片快照 ``target_base_sha``，并提供
全仓唯一的 sha 等值判定（``same_commit``）与快照/失配字段整形，供 kernel / api /
domains 各层共用，避免同一语义多份实现与阈值漂移：

- 下游 non_ff/conflict 以快照为基准（快照不变，判定结果就不会被后续基线推进
  静默推翻）；
- 快照与实时 base tip 不一致 → 显式记录 ``base_sha_mismatch``，并把原因（旧快照 /
  实时 tip / 时点）落到卡片 payload，供重派与可观测；
- 重派时卡片改用新的实时快照，并保留 ``base_sha_snapshot`` 作为失配审计；后续
  对齐派发显式清空失配标记，避免事件详情长期误报。

模块只做纯函数与 payload 字段整形，不做网络/账本查询；合入路径的账本回取放在
``src/api/git_repo_api._dispatch_base_snapshot``（api 层可跨域只读 runtime）。"""
from __future__ import annotations

from datetime import datetime, timezone

from src.kernel.config import log

MIN_SHA_LEN = 7

SNAPSHOT_FIELD = "target_base_sha"
SNAPSHOT_REF_FIELD = "target_base_ref"
SNAPSHOT_SOURCE_FIELD = "target_base_sha_source"
SNAPSHOT_AT_FIELD = "target_base_sha_at"
SNAPSHOT_ERROR_FIELD = "target_base_sha_error"
SNAPSHOT_UNRESOLVED_FIELD = "target_base_sha_unresolved"

MISMATCH_FIELD = "base_sha_mismatch"
MISMATCH_SNAPSHOT_FIELD = "base_sha_snapshot"
MISMATCH_LIVE_FIELD = "base_sha_live"
MISMATCH_REASON_FIELD = "base_sha_mismatch_reason"
MISMATCH_AT_FIELD = "base_sha_mismatch_at"
REDISPATCH_FIELD = "base_sha_redispatched"

SOURCE_API = "pulls.get:base.sha"
SOURCE_PAYLOAD = "payload:base.sha"
SOURCE_OPEN_PR = "open_pr:base.sha"
SOURCE_BRANCH_TIP = "api:branch_tip"
SOURCE_EXISTING_SNAPSHOT = "existing_snapshot"
SOURCE_UNRESOLVED = "unresolved"
MISMATCH_REASON_BASELINE_ADVANCED = "baseline_advanced"

# Issue #6609：解析失败必须给出可判定的显式错误码，禁止静默回落仓库默认分支。
ERROR_NO_BASE_SHA = "no_base_sha"
ERROR_TARGET_BRANCH_UNRESOLVED = "target_branch_unresolved"
ERROR_TARGET_BRANCH_NOT_FOUND = "target_branch_not_found"
ERROR_VCS_UNREACHABLE = "vcs_unreachable"
ERROR_REPO_NOT_FOUND = "repo_not_found"

def same_commit(left: str, right: str) -> bool:
    """短/全 sha 判同一提交：相等或较短一方是较长一方的前缀。

    全仓唯一实现（Issue #5514 QA）：``merge_readiness`` / ``a2a_sha_authority`` /
    ``qa_verdict_dispatch_guard`` 统一调用本函数，阈值与前缀规则不再各自维护。
    任一侧短于 ``MIN_SHA_LEN`` 视为不可判定（False）。
    """
    a = str(left or "").strip().lower()
    b = str(right or "").strip().lower()
    if len(a) < MIN_SHA_LEN or len(b) < MIN_SHA_LEN:
        return False
    if a == b:
        return True
    if len(a) <= len(b):
        return b.startswith(a)
    return a.startswith(b)


def snapshot_fields(base_sha: str, base_ref: str = "",
                    source: str = SOURCE_API, resolved_at: str = "") -> dict:
    """构造卡片快照字段（Issue #5514）。

    ``base_sha`` 为空时仍返回字段，显式标 ``source=unresolved``、
    ``target_base_sha_unresolved=True`` 与错误码，让下游能区分「没有快照」与
    「快照恰好为空」，而不是静默派发空快照。
    """
    sha = str(base_sha or "").strip()
    at = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    out = {
        SNAPSHOT_FIELD: sha,
        SNAPSHOT_SOURCE_FIELD: (str(source or "").strip() or SOURCE_API)
        if sha else SOURCE_UNRESOLVED,
        SNAPSHOT_AT_FIELD: at if sha else "",
    }
    # Issue #6874: omit target_base_ref when no candidate branch instead of
    # writing an empty string — the contract enforces minLength:1 when the
    # key is present; consumers use .get() or fallback for the missing case.
    ref = str(base_ref or "").strip()
    if ref:
        out[SNAPSHOT_REF_FIELD] = ref
    if not sha:
        out[SNAPSHOT_ERROR_FIELD] = ERROR_NO_BASE_SHA
        out[SNAPSHOT_UNRESOLVED_FIELD] = True
    return out


def resolved_snapshot_fields(base_sha: str, base_ref: str = "",
                             source: str = SOURCE_API, resolved_at: str = "") -> dict:
    """构造「已解析」快照字段，并显式清除历史 unresolved/error 标记。

    Issue #6609：unresolved 卡片重新解析命中后必须可闭环——只写 ``target_base_sha``
    而保留旧的 ``target_base_sha_unresolved=true`` / ``target_base_sha_error`` 会让事件
    详情与提示词继续误报。因此命中路径统一产出可覆盖旧值的 False/空串。
    """
    out = snapshot_fields(base_sha, base_ref, source, resolved_at)
    if str(base_sha or "").strip():
        out[SNAPSHOT_ERROR_FIELD] = ""
        out[SNAPSHOT_UNRESOLVED_FIELD] = False
    return out


def target_base_sha_from_payload(payload) -> str:
    """从卡片 payload 取目标 base sha 快照（兼容 webhook 原始 PR 对象）。

    优先级：本模块快照字段 → 通用 ``base_sha`` → PR/MR 对象 base/target → 文本无。
    全仓唯一实现（Issue #5514 QA）；``prompt_builder`` 直接复用本函数。
    """
    if not isinstance(payload, dict):
        return ""
    for key in (SNAPSHOT_FIELD, "base_sha", "target_base"):
        val = str(payload.get(key) or "").strip()
        if len(val) >= MIN_SHA_LEN:
            return val
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if isinstance(pr_obj, dict):
        base = pr_obj.get("base") if isinstance(pr_obj.get("base"), dict) else {}
        target = pr_obj.get("target") if isinstance(pr_obj.get("target"), dict) else {}
        for val in (base.get("sha"), target.get("sha"), pr_obj.get("base_sha")):
            s = str(val or "").strip()
            if len(s) >= MIN_SHA_LEN:
                return s
    obj_attrs = payload.get("object_attributes") or {}
    if isinstance(obj_attrs, dict):
        for val in (obj_attrs.get("target_branch_sha"), obj_attrs.get("base_sha")):
            s = str(val or "").strip()
            if len(s) >= MIN_SHA_LEN:
                return s
    return ""


def target_base_ref_from_payload(payload) -> str:
    """从卡片 payload 取目标分支名（仅用于展示/审计，不参与快照判定）。"""
    if not isinstance(payload, dict):
        return ""
    val = str(payload.get(SNAPSHOT_REF_FIELD) or payload.get("target_branch") or "").strip()
    if val:
        return val
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if isinstance(pr_obj, dict):
        base = pr_obj.get("base") if isinstance(pr_obj.get("base"), dict) else {}
        target = pr_obj.get("target") if isinstance(pr_obj.get("target"), dict) else {}
        for v in (base.get("ref"), target.get("ref"), pr_obj.get("target_branch"),
                  pr_obj.get("base_branch")):
            s = str(v or "").strip()
            if s:
                return s
    return ""


def non_ff_basis(payload) -> str:
    """下游 non_ff/conflict 判定应使用的 base：卡片快照优先，无快照才退回空串。

    显式不回落实时 tip：实时 tip 是 #5514 反复失效的根因；调用方拿到空串时应
    走 unresolved 告警，而不是偷偷改基准。
    """
    return target_base_sha_from_payload(payload)


def detect_mismatch(snapshot_sha: str, live_sha: str) -> dict:
    """快照与实时 base tip 的失配判定。

    返回 ``{mismatch, reason, snapshot, live}``；任一为空（无快照/解析失败）时
    ``mismatch=False``，由调用方显式标注 unresolved，而不是误报失配。
    """
    snap = str(snapshot_sha or "").strip()
    live = str(live_sha or "").strip()
    if not snap or not live:
        return {"mismatch": False, "reason": "", "snapshot": snap, "live": live}
    if same_commit(snap, live):
        return {"mismatch": False, "reason": "", "snapshot": snap, "live": live}
    return {"mismatch": True, "reason": MISMATCH_REASON_BASELINE_ADVANCED,
            "snapshot": snap, "live": live}


def mark_base_sha_mismatch(payload: dict | None, snapshot_sha: str, live_sha: str,
                           *, at: str = "", redispatch: bool = True) -> dict:
    """在卡片 payload 写入 ``base_sha_mismatch`` 失配标记并返回字段。

    失配不静默：``base_sha_snapshot`` 保留旧快照，``base_sha_live`` 记录实时 tip，
    ``base_sha_redispatched`` 标记当前派发已用新快照重派。仅整形 payload，
    实际重派动作由派发链路消费该标记执行。
    """
    stamp = str(at or "").strip() or datetime.now(timezone.utc).isoformat()
    fields = {
        MISMATCH_FIELD: True,
        MISMATCH_SNAPSHOT_FIELD: str(snapshot_sha or "").strip(),
        MISMATCH_LIVE_FIELD: str(live_sha or "").strip(),
        MISMATCH_REASON_FIELD: MISMATCH_REASON_BASELINE_ADVANCED,
        MISMATCH_AT_FIELD: stamp,
        REDISPATCH_FIELD: bool(redispatch),
    }
    if isinstance(payload, dict):
        payload.update(fields)
    log.warning("base_sha_mismatch snapshot={} live={} reason={} redispatch={}".format(
        (fields[MISMATCH_SNAPSHOT_FIELD] or "-")[:12],
        (fields[MISMATCH_LIVE_FIELD] or "-")[:12],
        fields[MISMATCH_REASON_FIELD], fields[REDISPATCH_FIELD]))
    return fields


def clear_base_sha_mismatch(payload: dict, persisted: dict | None = None) -> dict:
    """对齐派发时显式清空失配/重派标记，保留 ``base_sha_snapshot`` 审计。

    仅当历史确实带过失配标记时才写清空字段，避免给正常派发增加噪声；返回需要
    合并回事件 payload 的清空字段（供 ``merge_event_payload`` 覆盖旧值）。
    """
    persisted = persisted if isinstance(persisted, dict) else {}
    had = bool(payload.get(MISMATCH_FIELD) or persisted.get(MISMATCH_FIELD))
    if not had:
        return {}
    audit = (str(payload.get(MISMATCH_SNAPSHOT_FIELD) or "").strip()
             or str(persisted.get(MISMATCH_SNAPSHOT_FIELD) or "").strip())
    cleared = {
        MISMATCH_FIELD: False,
        MISMATCH_LIVE_FIELD: "",
        MISMATCH_REASON_FIELD: "",
        MISMATCH_AT_FIELD: "",
        REDISPATCH_FIELD: False,
    }
    if audit:
        cleared[MISMATCH_SNAPSHOT_FIELD] = audit
    if isinstance(payload, dict):
        payload.update(cleared)
    return cleared


def evaluate_non_ff(snapshot_base: str, head_sha: str, is_ancestor) -> dict:
    """以快照为基准判定 non_ff（head 是否为快照 base 的后代）。

    ``is_ancestor(base, head)`` 由调用方注入（git merge-base / compare API），
    保持纯函数便于测试。无快照或判定异常返回 ``passed=None``（显式 unresolved）。
    """
    base = str(snapshot_base or "").strip()
    head = str(head_sha or "").strip()
    if not base or not head:
        return {"passed": None, "basis": base, "reason": "no_base_snapshot"}
    try:
        ok = is_ancestor(base, head)
    except Exception as e:  # noqa: BLE001 - 判定异常显式 unresolved，不伪造通过
        return {"passed": None, "basis": base, "reason": f"ancestor_check_failed: {e}"}
    if ok is None:
        return {"passed": None, "basis": base, "reason": "ancestor_check_unresolved"}
    return {
        "passed": bool(ok),
        "basis": base,
        "reason": ("head_descends_from_base_snapshot" if ok
                   else "head_not_descendant_of_base_snapshot"),
    }


def evaluate_conflict(snapshot_base: str, live_base: str) -> dict:
    """冲突校验的基准选择：快照 == 实时 base 时结果可直接沿用；否则显式失配。

    返回 ``{basis, mismatch, reason}``。``basis`` **只取快照**，快照为空时返回
    空串（reason=no_base_snapshot），显式不回落实时 tip——否则会重回「基线推进
    静默推翻旧结论」的 #5514 根因。
    """
    mm = detect_mismatch(snapshot_base, live_base)
    basis = str(snapshot_base or "").strip()
    return {
        "basis": basis,
        "mismatch": bool(mm["mismatch"]),
        "reason": (MISMATCH_REASON_BASELINE_ADVANCED if mm["mismatch"]
                   else ("base_snapshot_aligned" if mm["snapshot"] else "no_base_snapshot")),
    }
