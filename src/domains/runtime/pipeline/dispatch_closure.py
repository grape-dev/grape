"""派发链路的四段闭环（Issue #6583）。

本模块是「决策三态 → 派发回执 → 收尾断言 → 失败分层」的唯一纯函数来源，
供派发入口、事件存储与收尾链路复用。各段都产出可落事件的结构化结论：

- 决策三态：``proceed`` / ``fail(reason, phase)`` / ``skip(reason, phase)``。
  ``fail`` 与 ``skip`` 都意味着本次不派发，调用方必须落显式事件，不得静默 return。
- 派发回执：``accepted → dispatched → picked → started``，失败转
  ``failed(error_class)``；回执幂等键由 issue、目标节点与真实 event seq 组成。
- 有界重试：次数与退避梯度由 ``DEFAULT_MAX_RETRIES`` / ``DEFAULT_RETRY_DELAYS``
  承载；目标节点存在活跃事件时拒绝重试，防止双跑。
- 收尾断言：空结果、仅开场白/计划句不得标记 completed；无交付证据的判定由
  既有 ``delivery_verify`` 在收尾链路覆盖。
- 失败分层：sandbox_evict / SIGKILL / exit=-9 / OOM / 执行器不可达归 infra，
  其余归 business；只有 infra 才值得重派与告警。
"""
from __future__ import annotations

import re

DECISION_PROCEED = "proceed"
DECISION_FAIL = "fail"
DECISION_SKIP = "skip"

PHASE_PRECHECK = "precheck"
PHASE_NODE_CHECK = "node_check"
PHASE_SCENE_ROUTING = "scene_routing"
PHASE_BASE_SHA_CHECK = "base_sha_check"
PHASE_ISSUE_LEASE = "issue_lease"

# Issue #7290：派发卡片基线快照不可解析/同 Issue 重复在跑的可追溯原因码。
REASON_TARGET_BASE_SHA_UNRESOLVED = "target_base_sha_unresolved"
REASON_DUPLICATE_DISPATCH_INFLIGHT = "duplicate_dispatch_inflight"

DISPATCH_RECEIPT_PAYLOAD_KEY = "dispatch_receipt"

RECEIPT_ACCEPTED = "accepted"
RECEIPT_DISPATCHED = "dispatched"
RECEIPT_PICKED = "picked"
RECEIPT_STARTED = "started"
RECEIPT_FAILED = "failed"
RECEIPT_STATES = (
    RECEIPT_ACCEPTED,
    RECEIPT_DISPATCHED,
    RECEIPT_PICKED,
    RECEIPT_STARTED,
    RECEIPT_FAILED,
)

# QA B2（Issue #6583）：有界重试参数——当前为临时工作值，定案需实测收敛。
# 五源注释（pending-values 登记：docs/issue-6583/pending-values.md）：
#   1. 取值来源：本批派发链路闭环新增（Issue #6583 spec §有界重试），非既有配置迁移
#   2. 上游约束：无——本服务自管，不透传上游参数
#   3. 影响面：infra 层失败重派次数与总耗时窗口（max 2 次，30s+120s=150s 最坏延迟）
#   4. 回退路径：env MAX_RETRIES / RETRY_DELAYS_SECONDS 可覆盖（见 dispatch 入口）
#   5. 定案证据：<undecided: 需要 infra 失败重派成功率与耗时分布实测来收敛
#      （次数过多放大无效重派负载，过少漏掉瞬时 infra 恢复；退避梯度同理）>
DEFAULT_MAX_RETRIES = 2  # <undecided: pending-values>
DEFAULT_RETRY_DELAYS = (30, 120)  # <undecided: pending-values>

FAILURE_LAYER_INFRA = "infra"
FAILURE_LAYER_BUSINESS = "business"

# infra 判据按词边界匹配：裸子串 "oom" 会命中 room/zoom/bloom，误判后触发错误重派与告警。
_INFRA_RE = re.compile(
    r"sandbox[_\s-]?evict|sigkill|killed_by[=:\s]*sigkill|"
    r"\boom\b|oom[_\s-]?killed|out\s+of\s+memory|"
    r"executor[_\s]*unreachable|dispatch[_\s]*unreachable|执行器不可达",
    re.IGNORECASE,
)

_OPENING_ONLY_RE = re.compile(
    r"^\s*(?:ok(?:ay)?[,.!]?\s*)?(?:"
    r"i(?:'ll| will| am going to|'m going to)|let me|let's|"
    r"i(?:'m| am) (?:going to|starting|reading)|first[, ]|to start|"
    r"i will start|i will begin|starting with|begin by"
    r")\b",
    re.IGNORECASE,
)
_OPENING_ONLY_CN_PREFIXES = (
    "我会", "我先", "让我", "首先", "现在开始", "现在先",
    "接下来先", "好的，我", "好的,我", "先看",
)


def decision_proceed(phase: str = "") -> dict:
    return {"decision": DECISION_PROCEED, "proceed": True,
            "reason": "", "phase": phase or ""}


def decision_fail(reason: str, phase: str) -> dict:
    return {"decision": DECISION_FAIL, "proceed": False,
            "reason": str(reason or "").strip()[:300], "phase": phase or ""}


def decision_skip(reason: str, phase: str = "") -> dict:
    return {"decision": DECISION_SKIP, "proceed": False,
            "reason": str(reason or "").strip()[:300], "phase": phase or ""}


def is_blocking(decision: dict | str) -> bool:
    """本次是否不派发（fail 与 skip 都阻断派发）。"""
    value = decision.get("decision") if isinstance(decision, dict) else decision
    return str(value or "") in (DECISION_FAIL, DECISION_SKIP)


def must_emit_failed(decision: dict | str) -> bool:
    """是否必须落显式失败/审计事件（fail 与 skip 都不允许静默返回）。"""
    return is_blocking(decision)


def decision_from_scene_check(check: dict | None) -> dict:
    """把 ``task_type_routing.check_scene_for_task`` 的结果归一为三态。

    无任务类型前缀或节点全部命中 → proceed；有前缀但场景找不到或缺少必要
    节点 → fail，reason 带缺失节点，phase 为 node_check。
    """
    check = check or {}
    prefix = str(check.get("prefix") or "")
    if not prefix:
        return decision_proceed()
    if check.get("ok"):
        return decision_proceed(PHASE_NODE_CHECK)
    if not check.get("scene_found"):
        return decision_fail(
            f"场景 {check.get('scene_id') or '-'} 未登记或读取失败，无法确认节点链",
            PHASE_SCENE_ROUTING)
    missing = [str(x) for x in (check.get("missing") or [])]
    return decision_fail(
        f"任务类型 [{prefix}] 缺少必要节点 {', '.join(missing) or '-'}",
        PHASE_NODE_CHECK)


def evaluate_target_base_sha_gate(payload: dict | None, *, agent_name: str = "") -> dict:
    """派发前基线快照闸门（Issue #7290）：unresolved 且无可用 sha 即 fail-closed。

    只对 **coding 建 PR 卡**生效：qa/issue/vod 不产出 PR，其 base 解析失败不应拦下
    正常移交。``target_branch_unresolved`` 表示卡片没有声明目标分支（缺失的只是默认
    分支候选提示，见 ``resolve_target_base_sha``），不是「已知基线解析失败」——这类
    无快照卡片交下游 non_ff 按缺快照告警，不在此硬拦。反之 ``vcs_unreachable`` /
    ``target_branch_not_found`` / ``repo_not_found`` 等是「已声明基线却解析失败」，
    才是本闸要 fail-closed 的对象。已解析/已刷新（即便残留历史标记）或带既有快照
    （本次刷新失败）照常放行。阻断走 fail 三态与 ``base_sha_check`` 阶段，原因码供
    告警与追溯，调用方必须落显式失败事件。
    """
    from src.kernel.sha_snapshot import (
        ERROR_TARGET_BRANCH_UNRESOLVED, SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD,
        SNAPSHOT_REF_FIELD, SNAPSHOT_UNRESOLVED_FIELD,
    )

    p = payload if isinstance(payload, dict) else {}
    sha = str(p.get(SNAPSHOT_FIELD) or "").strip()
    if sha or not bool(p.get(SNAPSHOT_UNRESOLVED_FIELD)):
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    if str(agent_name or "").strip().lower() != "coding":
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    err = str(p.get(SNAPSHOT_ERROR_FIELD) or "").strip()
    if err == ERROR_TARGET_BRANCH_UNRESOLVED:
        return decision_proceed(PHASE_BASE_SHA_CHECK)
    ref = str(p.get(SNAPSHOT_REF_FIELD) or "").strip()
    decision = decision_fail(
        f"{REASON_TARGET_BASE_SHA_UNRESOLVED}: target_base_ref={ref or '-'} "
        f"error={err or '-'} agent={agent_name or '-'}", PHASE_BASE_SHA_CHECK)
    decision["reason_code"] = REASON_TARGET_BASE_SHA_UNRESOLVED
    return decision


def evaluate_issue_dispatch_lease(inflight: dict | None, *,
                                  lease_key: str = "") -> dict:
    """同 Issue 已有更早派发在跑 → skip（Issue #7290）。

    ``inflight`` 由派发入口按 ``repo_key + issue_number`` 查出；命中时返回 skip 且
    原因码固定为 ``duplicate_dispatch_inflight``，供调用方指向在跑会话。未命中返回
    proceed。skip 与 fail 一样必须落显式事件，禁止被兜底吞成 ``status=ok``。
    """
    if not isinstance(inflight, dict) or not inflight:
        return decision_proceed(PHASE_ISSUE_LEASE)
    seq = int(inflight.get("seq") or 0)
    decision = decision_skip(
        f"{REASON_DUPLICATE_DISPATCH_INFLIGHT}: existing_seq={seq} "
        f"status={inflight.get('status') or '-'} lease={lease_key or '-'}",
        PHASE_ISSUE_LEASE)
    decision["reason_code"] = REASON_DUPLICATE_DISPATCH_INFLIGHT
    decision["existing_seq"] = seq
    decision["existing_event"] = inflight
    return decision


def receipt_idempotency_key(issue: str, target_node: str, event_seq: int) -> str:
    """回执幂等键 = issue + 目标节点 + event seq。"""
    return f"dispatch:{str(issue or '').strip()}:{str(target_node or '').strip()}:{int(event_seq or 0)}"


def build_dispatch_receipt(state: str, *, issue: str = "", target_node: str = "",
                           event_seq: int = 0, error_class: str = "",
                           reason: str = "", at: str = "") -> dict:
    """构造一份派发回执；state 不在允许集时按 failed 处理，避免「无状态」回执。"""
    _state = str(state or "").strip()
    if _state not in RECEIPT_STATES:
        _state = RECEIPT_FAILED
    out = {
        "state": _state,
        "issue": str(issue or ""),
        "target_node": str(target_node or ""),
        "event_seq": int(event_seq or 0),
        "idempotency_key": receipt_idempotency_key(issue, target_node, event_seq),
    }
    if at:
        out["at"] = str(at)
    if _state == RECEIPT_FAILED:
        out["error_class"] = str(error_class or FAILURE_LAYER_BUSINESS)
        out["reason"] = str(reason or "")[:300]
    return out


def retry_delay_seconds(attempt: int, delays=DEFAULT_RETRY_DELAYS) -> int:
    """第 ``attempt`` 次重试前的退避秒数（attempt 从 1 开始）。"""
    seq = tuple(int(x) for x in delays) or DEFAULT_RETRY_DELAYS
    idx = max(0, int(attempt or 1) - 1)
    return seq[min(idx, len(seq) - 1)]


def plan_dispatch_retry(attempt: int, *, has_active_event: bool = False,
                        max_retries: int = DEFAULT_MAX_RETRIES,
                        delays=DEFAULT_RETRY_DELAYS) -> dict:
    """规划一次派发失败重试。

    ``has_active_event=True`` 表示目标节点当前仍有活跃事件，重试会造成双跑，
    直接拒绝；``attempt`` 达到上限同样拒绝并给出 exhausted。
    """
    done = int(attempt or 0)
    if has_active_event:
        return {"retry": False, "reason": "target_active_event", "attempt": done}
    if done >= int(max_retries):
        return {"retry": False, "reason": "exhausted", "attempt": done}
    nxt = done + 1
    return {"retry": True, "attempt": nxt, "max_retries": int(max_retries),
            "delay_seconds": retry_delay_seconds(nxt, delays)}


def is_opening_only(text: str) -> bool:
    """结果是否只是开场白/计划句（尚未开始实际工作）。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    if not (_OPENING_ONLY_RE.match(raw)
            or raw.startswith(_OPENING_ONLY_CN_PREFIXES)):
        return False
    # 已包含结论/交付证据的多句正文不算「仅开场白」，即使以「我先」开头。
    evidence = re.search(
        r"(已|完成|提交|推送|修改|结论|done|completed|committed|pushed|created pr|"
        r"pull request|https?://)", raw, re.IGNORECASE)
    return evidence is None


def classify_dispatch_failure_layer(exit_code=None, error_text: str = "", cause: str = "",
                                    error_class: str = "",
                                    failure_info: dict | None = None) -> dict:
    """把派发/执行失败分成 infra / business 两层，并给出是否应重派。

    infra：sandbox_evict / SIGKILL / exit=-9 / OOM / 执行器不可达——重派 + 告警；
    business：业务/代码/配置失败——不重派，按普通失败收口。``error_class`` 统一取
    ``transient_retry.INFRA``，避免事件回执与重试队列各存一套 infra 编码。
    """
    info = failure_info if isinstance(failure_info, dict) else {}
    _cause = str(cause or info.get("cause") or "").strip().lower()
    _class = str(error_class or info.get("error_class") or "").strip().lower()
    _text = " ".join(str(x or "") for x in (
        error_text, info.get("reason"), info.get("message"), info.get("error_type"))).lower()
    try:
        _code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        _code = None
    _infra = False
    _detail = ""
    if _code == -9:
        _infra, _detail = True, "sigkill"
    elif _cause in ("sandbox_evict", "sigkill", "oom_killed", "host_shutdown"):
        _infra, _detail = True, _cause
    elif _class in ("infra", "infra_transient") or _class.startswith(
            ("dispatch_unreachable", "executor_unreachable")):
        _infra, _detail = True, _class
    else:
        _match = _INFRA_RE.search(_text)
        if _match:
            _infra, _detail = True, _match.group(0)
    if not _infra:
        _detail = _class or "business_failure"
    return {
        "layer": FAILURE_LAYER_INFRA if _infra else FAILURE_LAYER_BUSINESS,
        "detail": _detail,
        "redispatch": _infra,
        "alert": _infra,
    }


def is_infra_failure(layer: dict | str) -> bool:
    value = layer.get("layer") if isinstance(layer, dict) else layer
    return str(value or "") == FAILURE_LAYER_INFRA