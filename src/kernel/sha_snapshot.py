from __future__ import annotations

import os
from datetime import datetime, timezone

from src.kernel.config import log

MIN_SHA_LEN = 7

SNAPSHOT_FIELD = "target_base_sha"
SNAPSHOT_REF_FIELD = "target_base_ref"
ARTICLE_TARGET_BRANCH_ENV = "ARTICLE_TARGET_BRANCH"
TARGET_BASE_REF_ENV = "GRAPE_TARGET_BASE_REF"
SNAPSHOT_SOURCE_FIELD = "target_base_sha_source"
SNAPSHOT_PR_FIELD = "target_base_sha_pr"
SNAPSHOT_AT_FIELD = "target_base_sha_at"
SNAPSHOT_ERROR_FIELD = "target_base_sha_error"
SNAPSHOT_UNRESOLVED_FIELD = "target_base_sha_unresolved"
SNAPSHOT_NOT_APPLICABLE_FIELD = "target_base_sha_not_applicable"
EMPTY_REPO_FIELD = "empty_repo"
EMPTY_REPO_ENV = "GRAPE_TARGET_BASE_EMPTY_REPO"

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
SOURCE_EMPTY_REPO = "empty_repo"
SOURCE_UNRESOLVED = "unresolved"
SOURCE_NOT_APPLICABLE = "not_applicable"
MISMATCH_REASON_BASELINE_ADVANCED = "baseline_advanced"

ERROR_NO_BASE_SHA = "no_base_sha"
ERROR_TARGET_BRANCH_UNRESOLVED = "target_branch_unresolved"
ERROR_TARGET_BRANCH_NOT_FOUND = "target_branch_not_found"
ERROR_VCS_UNREACHABLE = "vcs_unreachable"
ERROR_REPO_NOT_FOUND = "repo_not_found"
ERROR_EMPTY_REPO = "empty_repo"

ERROR_NO_ASSOCIATED_PR = "no_associated_pr"
ERROR_PR_BASE_MISSING = "pr_base_missing"
ERROR_VCS = "vcs_error"

# 低层解析器把 VCS 失败表达为不可达 / 仓库不存在 / 查询异常 / 预检不可用；这些
# 都要归到 vcs_error，而不是「没有关联 PR」。分类只认错误码（``code`` 或
# ``code: detail`` 的前段），不扫自由文本，避免措辞里的 timeout/unreachable 误分。
# open_pr_precheck_failed / no_repo_token / issue_ref_filter_unavailable 是旧前缀，
# 保留用于兼容历史快照与旧载荷。
_VCS_ERROR_CODES = frozenset({
    "vcs_unreachable", "repo_not_found", "vcs_error",
    "pr_query_failed", "open_pr_precheck_failed",
    "no_repo_token", "issue_ref_filter_unavailable",
})


def classify_base_sha_error(low_error: str, *, has_associated_pr: bool) -> str:
    """把低层解析错误归并为卡片上的原因码（Issue #7191）。

    ``target_branch_unresolved`` 原样保留（有关联 PR 时归 ``pr_base_missing``）；
    VCS 不可达/查询异常优先归 ``vcs_error``；关联 PR 存在但取不到 base 归
    ``pr_base_missing``；其余（没有可用的关联 PR）归 ``no_associated_pr``。
    """
    code = str(low_error or "").strip().split(":", 1)[0].strip().lower()
    if code == ERROR_TARGET_BRANCH_UNRESOLVED and not has_associated_pr:
        return ERROR_TARGET_BRANCH_UNRESOLVED
    if code == ERROR_TARGET_BRANCH_UNRESOLVED:
        return ERROR_PR_BASE_MISSING if has_associated_pr else ERROR_TARGET_BRANCH_UNRESOLVED
    if code == ERROR_TARGET_BRANCH_NOT_FOUND:
        return ERROR_PR_BASE_MISSING if has_associated_pr else ERROR_TARGET_BRANCH_UNRESOLVED
    if code in _VCS_ERROR_CODES:
        return ERROR_VCS
    if has_associated_pr:
        return ERROR_PR_BASE_MISSING
    return ERROR_NO_ASSOCIATED_PR

def same_commit(left: str, right: str) -> bool:
    a = str(left or "").strip().lower()
    b = str(right or "").strip().lower()
    if len(a) < MIN_SHA_LEN or len(b) < MIN_SHA_LEN:
        return False
    if a == b:
        return True
    if len(a) <= len(b):
        return b.startswith(a)
    return a.startswith(b)


def branch_refs_match(left: str, right: str) -> bool:
    """两个分支引用是否指向同一分支（剥离 refs/heads、origin 等前缀后精确比对）。"""
    from src.kernel.baseline_naming import strip_branch_ref
    a = strip_branch_ref(left)
    b = strip_branch_ref(right)
    return bool(a) and bool(b) and a == b


def snapshot_fields(base_sha: str, base_ref: str = "",
                    source: str = SOURCE_API, resolved_at: str = "") -> dict:
    sha = str(base_sha or "").strip()
    at = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    out = {
        SNAPSHOT_FIELD: sha,
        SNAPSHOT_SOURCE_FIELD: (str(source or "").strip() or SOURCE_API)
        if sha else SOURCE_UNRESOLVED,
        SNAPSHOT_AT_FIELD: at if sha else "",
    }
    ref = str(base_ref or "").strip()
    if ref:
        out[SNAPSHOT_REF_FIELD] = ref
    if not sha:
        out[SNAPSHOT_ERROR_FIELD] = ERROR_NO_BASE_SHA
        out[SNAPSHOT_UNRESOLVED_FIELD] = True
    out[EMPTY_REPO_FIELD] = False
    return out


def resolved_snapshot_fields(base_sha: str, base_ref: str = "",
                             source: str = SOURCE_API, resolved_at: str = "") -> dict:
    """构造「已解析」快照字段，并显式清除历史 unresolved/error/empty_repo 标记。

    Issue #6609：unresolved 卡片重新解析命中后必须可闭环——只写 ``target_base_sha``
    而保留旧的 ``target_base_sha_unresolved=true`` / ``target_base_sha_error`` 会让事件
    详情与提示词继续误报。因此命中路径统一产出可覆盖旧值的 False/空串。
    Issue #7722：空仓首次 push 建立远端引用后，解析命中必须清除 ``empty_repo``，
    增量门禁据此自动恢复默认分支基线口径。
    """
    out = snapshot_fields(base_sha, base_ref, source, resolved_at)
    if str(base_sha or "").strip():
        out[SNAPSHOT_ERROR_FIELD] = ""
        out[SNAPSHOT_UNRESOLVED_FIELD] = False
        out[EMPTY_REPO_FIELD] = False
    return out


def empty_repo_snapshot_fields(base_ref: str = "",
                               resolved_at: str = "") -> dict:
    """构造空仓库基线状态字段（Issue #7722）。

    远端无任何引用时默认分支尚不存在，没有任何 commit 可作为 base sha；这是
    合法初始态而非解析失败。显式标记 ``empty_repo=True`` 并关闭 unresolved
    （``target_base_sha_unresolved=False``），错误码固定 ``empty_repo``，让派发
    闸门放行、预检/增量门禁跳过 ``origin/<default>...HEAD`` 比较。
    """
    ref = str(base_ref or "").strip()
    at = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    out = {
        SNAPSHOT_FIELD: "",
        SNAPSHOT_SOURCE_FIELD: SOURCE_EMPTY_REPO,
        SNAPSHOT_AT_FIELD: at,
        SNAPSHOT_ERROR_FIELD: ERROR_EMPTY_REPO,
        SNAPSHOT_UNRESOLVED_FIELD: False,
        EMPTY_REPO_FIELD: True,
    }
    if ref:
        out[SNAPSHOT_REF_FIELD] = ref
    return out


def empty_repo_env_enabled(env=None) -> bool:
    """Whether the task env currently carries the empty-repo baseline flag."""
    source = os.environ if env is None else env
    try:
        return str(source.get(EMPTY_REPO_ENV) or "").strip() == "1"
    except Exception:  # noqa: BLE001 - malformed env mapping is not enabled
        return False


def not_applicable_snapshot_fields(base_ref: str = "",
                                   resolved_at: str = "") -> dict:
    at = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    return {
        SNAPSHOT_FIELD: "",
        SNAPSHOT_REF_FIELD: str(base_ref or "").strip(),
        SNAPSHOT_SOURCE_FIELD: SOURCE_NOT_APPLICABLE,
        SNAPSHOT_AT_FIELD: at,
        SNAPSHOT_ERROR_FIELD: "",
        SNAPSHOT_UNRESOLVED_FIELD: False,
        SNAPSHOT_NOT_APPLICABLE_FIELD: True,
        EMPTY_REPO_FIELD: False,
    }


def _card_has_pr_anchor(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    raw = str(payload.get("pr_number") if payload.get("pr_number") is not None else "")
    raw = raw.strip().lstrip("#")
    if raw and raw != "0":
        return True
    for key in ("pull_request", "merge_request"):
        obj = payload.get(key)
        if isinstance(obj, dict) and str(obj.get("number") or "").strip():
            return True
    return False


def is_applicable_card(agent_name: str, payload) -> bool:
    if isinstance(payload, dict):
        if payload.get(SNAPSHOT_NOT_APPLICABLE_FIELD) is True:
            return False
        from src.kernel.delivery_mode import (
            DELIVERY_MODE_CODE_PR, delivery_mode_from_payload,
        )
        mode = delivery_mode_from_payload(payload)
        if mode and mode != DELIVERY_MODE_CODE_PR:
            return False
    if _card_has_pr_anchor(payload):
        return True
    return str(agent_name or "").strip().lower() == "coding"


def target_base_sha_from_payload(payload) -> str:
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


def inject_article_target_branch_env(env_extra: dict, base_ref: str = "") -> None:
    """Issue #7637：以与 GRAPE_TARGET_BASE_REF 同源的值补齐 ARTICLE_TARGET_BRANCH。

    sre 归档合并门只读 ARTICLE_TARGET_BRANCH；派发卡片提供 target_base_ref 时，
    任务 env 必须同时拿到该分支，缺失才补齐，未提供目标分支或不覆盖已有显式值。
    """
    if not isinstance(env_extra, dict):
        return
    ref = str(base_ref or "").strip()
    if not ref:
        return
    if not str(env_extra.get(ARTICLE_TARGET_BRANCH_ENV) or "").strip():
        env_extra[ARTICLE_TARGET_BRANCH_ENV] = ref


HEAD_PAYLOAD_FIELDS = (
    "delivery_sha", "_review_head_sha", "review_head_sha", "head_sha",
    "_qa_verdict_head_sha", "reviewed_head_sha", "_reviewed_head_sha",
)


def observed_head_sha_from_payload(payload) -> str:
    """事件实际读取的 PR head sha（Issue #7640 的 ``observed_head_sha``）。

    同一事件可能由不同派发分支写入不同键（qa 复审 ``_review_head_sha``、
    coding remediation ``_qa_verdict_head_sha``、webhook 原始 PR 对象等），按
    ``HEAD_PAYLOAD_FIELDS`` → 派发注入的 ``GRAPE_REVIEW_HEAD_SHA`` → PR/MR 对象
    head 的顺序取值；缺失或非 sha 返回空串，调用方按未知处理，绝不伪造。
    """
    if isinstance(payload, str):
        import json

        try:
            payload = json.loads(payload)
        except Exception:
            return ""
    if not isinstance(payload, dict):
        return ""
    for key in HEAD_PAYLOAD_FIELDS:
        val = str(payload.get(key) or "").strip().lower()
        if len(val) >= MIN_SHA_LEN:
            return val
    env_extra = payload.get("_env_extra")
    if isinstance(env_extra, dict):
        val = str(env_extra.get("GRAPE_REVIEW_HEAD_SHA") or "").strip().lower()
        if len(val) >= MIN_SHA_LEN:
            return val
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if isinstance(pr_obj, dict):
        head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
        val = str(head.get("sha") or pr_obj.get("sha") or "").strip().lower()
        if len(val) >= MIN_SHA_LEN:
            return val
    return ""


def non_ff_basis(payload) -> str:
    """下游 non_ff/conflict 判定应使用的 base：卡片快照优先，无快照才退回空串。

    显式不回落实时 tip：实时 tip 是 #5514 反复失效的根因；调用方拿到空串时应
    走 unresolved 告警，而不是偷偷改基准。
    """
    return target_base_sha_from_payload(payload)


def detect_mismatch(snapshot_sha: str, live_sha: str) -> dict:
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
    base = str(snapshot_base or "").strip()
    head = str(head_sha or "").strip()
    if not base or not head:
        return {"passed": None, "basis": base, "reason": "no_base_snapshot"}
    try:
        ok = is_ancestor(base, head)
    except Exception as e:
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
    mm = detect_mismatch(snapshot_base, live_base)
    basis = str(snapshot_base or "").strip()
    return {
        "basis": basis,
        "mismatch": bool(mm["mismatch"]),
        "reason": (MISMATCH_REASON_BASELINE_ADVANCED if mm["mismatch"]
                   else ("base_snapshot_aligned" if mm["snapshot"] else "no_base_snapshot")),
    }
