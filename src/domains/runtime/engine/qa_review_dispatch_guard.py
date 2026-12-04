"""Issue #5132：QA 复审派发前的「同 (PR, head_sha) 去重 / 下游 coding 运行中」门禁。

背景：同一 PR head 未变更且下游 coding 仍 running/queued 时，a2a_event 仍会重复
触发 QA 复审，重复产出审查报告并重复尝试 A2A 交办，浪费算力且可能产生相互矛盾
的审查结论。

本模块是 #5034（coding 派发按最新 QA verdict head 门禁）在 QA 复审触发侧的对称
补全，复用同一状态源（events 表 a2a_event payload）：

1. ``evaluate_qa_review_dispatch``：QA 派发前判定，``action`` ∈
   ``allow`` / ``dedupe`` / ``delay``：
   - 同 PR 最新一条 QA 事件已完成且被审 head 与 PR 当前 head 一致 → ``dedupe``；
   - 同 PR 下游 coding 事件仍 running/queued → ``delay``（合并/延迟，待其终态）；
   - head 已变化 / 无历史 QA → ``allow``；
   - ``force=true`` 显式复审 → ``allow`` 并记录旁路原因；
   - 任一状态读取/解析异常 → fail-open ``allow`` 并告警（门禁故障不得阻断复审）。

Issue #5379：``exclude_seq`` 是发起方自身事件（source=self）。自身事件不构成对目标
节点的真实占用，必须精确排除，否则 coding 在自己事件 running 期间向空闲 qa 发起
重审会被自己的事件判成「下游 active」，形成 qa↔coding 互相 downstream_running
的死锁。``delay`` 结果同时返回 ``blocking_seqs``，供拒绝响应/排队精确等待全部阻塞。
2. ``qa_review_gate_markers``：把门禁判定结果转成可查询的 payload 标记，
   随 qa 事件或跳过响应落库，满足「是否命中幂等跳过」可追溯。
"""
from __future__ import annotations

from src.kernel.config import log
from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
    _event_head_sha, _sha_aligned, resolve_live_pr_head,
)

REASON_FORCE_BYPASS = "force_bypass"
REASON_SAME_HEAD_DEDUPE = "qa_review_same_head_duplicate"
REASON_DOWNSTREAM_ACTIVE = "qa_review_downstream_coding_active"
REASON_HEAD_CHANGED = "qa_review_head_changed"
REASON_NO_PRIOR_REVIEW = "qa_review_no_prior_review"
REASON_NO_PR = "qa_review_no_pr"
REASON_LIVE_HEAD_UNRESOLVED = "live_head_unresolved_fail_open"
REASON_READ_FAIL_OPEN = "state_read_fail_open"

# 只有已完成的 QA 事件才算「该 head 已处理」；failed/cancelled 允许重试。
_QA_COMPLETED_STATUS = ("completed",)


def _normalize_pr(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def evaluate_qa_review_dispatch(repo_key: str, pr_number, issue_number=None,
                                exclude_seq: int = 0, force: bool = False) -> dict:
    """QA 复审派发前门禁判定。

    返回 ``{action, reason, head_sha, last_qa_seq, last_qa_head_sha,
    downstream_seq, downstream_status, blocking_seqs}``；``action`` ∈
    allow/dedupe/delay。``downstream_seq``/``downstream_status`` 取自同一条
    primary 活跃 coding 事件（最新）；``blocking_seqs`` 为全部活跃 coding 事件
    seq（升序），供拒绝响应/排队精确定位全部阻塞。状态读取/解析异常均
    fail-open（action=allow）并告警。
    """
    out = {"action": "allow", "reason": "", "head_sha": "",
           "last_qa_seq": 0, "last_qa_head_sha": "",
           "downstream_seq": 0, "downstream_status": "",
           "blocking_seqs": []}
    _pr = _normalize_pr(pr_number)
    if not (repo_key and _pr):
        out["reason"] = REASON_NO_PR
        return out
    if force:
        out["reason"] = REASON_FORCE_BYPASS
        log.info(f"qa review guard: force bypass (repo={repo_key} pr=#{_pr})")
        return out
    try:
        from src.domains.runtime.event_store import (
            find_active_coding_event_by_pr, find_latest_qa_event_by_pr,
        )

        live_sha, live_reason = resolve_live_pr_head(repo_key, _pr)
        out["head_sha"] = live_sha
        if not live_sha:
            log.warning(f"qa review guard: live head unresolved "
                        f"(repo={repo_key} pr=#{_pr} reason={live_reason or '-'}); "
                        f"fail-open dispatch")
            out["reason"] = REASON_LIVE_HEAD_UNRESOLVED
            return out

        latest = find_latest_qa_event_by_pr(repo_key, _pr)
        if latest:
            out["last_qa_seq"] = int(latest.get("seq") or 0)
            last_head = _event_head_sha(
                latest.get("payload") or {}, latest.get("result") or "",
                latest.get("summary") or "")
            out["last_qa_head_sha"] = last_head
            try:
                _exclude = int(exclude_seq or 0)
            except (TypeError, ValueError):
                _exclude = 0
            if (str(latest.get("status") or "").strip() in _QA_COMPLETED_STATUS
                    and not (_exclude and out["last_qa_seq"] == _exclude)
                    and last_head and _sha_aligned(last_head, live_sha)):
                out["action"] = "dedupe"
                out["reason"] = REASON_SAME_HEAD_DEDUPE
                return out

        downstream = find_active_coding_event_by_pr(
            repo_key, _pr, issue_number, exclude_seq=exclude_seq)
        if downstream:
            _primary = int(downstream.get("seq") or 0)
            _blocking = [int(s) for s in (downstream.get("blocking_seqs") or [])
                         if int(s or 0) > 0]
            if _primary and _primary not in _blocking:
                _blocking.append(_primary)
            out.update(action="delay", reason=REASON_DOWNSTREAM_ACTIVE,
                       downstream_seq=_primary,
                       downstream_status=str(downstream.get("status") or ""),
                       blocking_seqs=sorted(_blocking))
            return out

        out["reason"] = (REASON_HEAD_CHANGED if latest
                         else REASON_NO_PRIOR_REVIEW)
        return out
    except Exception as e:
        log.warning(f"qa review guard: evaluate failed "
                    f"(repo={repo_key} pr=#{_pr}); fail-open dispatch: {e}")
        out.update(action="allow", reason=REASON_READ_FAIL_OPEN)
        return out


def qa_review_gate_markers(gate: dict) -> dict:
    """门禁判定结果 → 可查询 payload 标记（仅在非空判定时写入）。"""
    if not isinstance(gate, dict):
        return {}
    action = str(gate.get("action") or "")
    if action not in ("allow", "dedupe", "delay"):
        return {}
    markers = {"_qa_review_gate_action": action,
               "_qa_review_gate_reason": str(gate.get("reason") or ""),
               "_qa_review_head_sha": str(gate.get("head_sha") or "")}
    if int(gate.get("last_qa_seq") or 0):
        markers["_qa_review_last_qa_seq"] = int(gate.get("last_qa_seq") or 0)
    if int(gate.get("downstream_seq") or 0):
        markers["_qa_review_downstream_seq"] = int(gate.get("downstream_seq") or 0)
    _blocking = sorted({int(s) for s in (gate.get("blocking_seqs") or [])
                        if int(s or 0) > 0})
    if _blocking:
        markers["_qa_review_blocking_seqs"] = _blocking
    return markers
