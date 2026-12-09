"""Issue #5132 / #5202：QA 复审派发前的「四元组幂等去重 / 下游 coding 运行中」门禁。

Issue #5202 在 #5132 的 (PR, head_sha) 基础上显式加入 ``round`` 维度：幂等键为
``(repo, pr_number, head_sha, round)``，同 head 不同轮次（r5→r6）合法放行；
上游 ``idempotency_key``（``*-qa-r<N>``）下沉为派发判据，head_sha 文本提取失败
时仍可凭同键命中。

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
    _event_head_sha, _sha_aligned, event_idempotency_key, event_round,
    normalize_round, resolve_live_pr_head,
)

REASON_FORCE_BYPASS = "force_bypass"
REASON_SAME_HEAD_DEDUPE = "qa_review_same_head_duplicate"
REASON_DOWNSTREAM_ACTIVE = "qa_review_downstream_coding_active"
REASON_HEAD_CHANGED = "qa_review_head_changed"
# Issue #5202：同 head 但上游幂等键轮次不同（r5→r6）→ 合法新轮回放行。
REASON_ROUND_CHANGED = "qa_review_round_changed"
# Issue #5202：同轮 QA 事件尚未终态，本次重入放行而不按已完成结论判重复。
REASON_PRIOR_NOT_TERMINAL = "qa_review_prior_not_terminal"
REASON_NO_PRIOR_REVIEW = "qa_review_no_prior_review"
REASON_NO_PR = "qa_review_no_pr"
REASON_LIVE_HEAD_UNRESOLVED = "live_head_unresolved_fail_open"
REASON_READ_FAIL_OPEN = "state_read_fail_open"

# 只有已完成的 QA 事件才算「该 head 已处理」；failed/cancelled 允许重试。
_QA_COMPLETED_STATUS = ("completed",)


def _normalize_pr(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def _is_completed(status) -> bool:
    """事件状态是否为「已完成」终态。"""
    return str(status or "").strip() in _QA_COMPLETED_STATUS


def _candidate_dedupe(candidate: dict, cur_key: str, live_sha: str,
                      exclude_seq: int) -> tuple[bool, int, str, int, str]:
    """候选 QA 事件是否与本次派发命中同一 ``(head_sha, round)`` 元组。

    命中条件：事件已完成、非发起方自身事件，且
    (a) 被审 head 与实时 head 对齐（head 维度），或
    (b) 幂等键完全相同（head_sha 文本提取失败时的键兜底，Issue #5202）。
    返回 ``(hit, seq, head_sha, round, idempotency_key)``；seq/round/key 供
    dedupe 分支统一回填，避免复用错误轮次的结论。
    """
    if not candidate:
        return False, 0, "", 0, ""
    seq = int(candidate.get("seq") or 0)
    if not _is_completed(candidate.get("status")):
        return False, 0, "", 0, ""
    if exclude_seq and seq == exclude_seq:
        return False, 0, "", 0, ""
    payload = candidate.get("payload") or {}
    head = _event_head_sha(payload, candidate.get("result") or "",
                           candidate.get("summary") or "")
    cand_key = str(candidate.get("idempotency_key") or "").strip()
    if not cand_key:
        cand_key = event_idempotency_key(payload)
    cand_round = normalize_round(candidate.get("round")) or event_round(
        payload, cand_key, candidate.get("result") or "",
        candidate.get("summary") or "")
    if head and live_sha:
        # 双方 head 均可解析：以 head 对齐为准；head 已变更时即便幂等键相同也
        # 不判重复（四元组 head_sha 不同 = 需要复审新 head）。
        if _sha_aligned(head, live_sha):
            return True, seq, head, cand_round, cand_key
        return False, seq, head, cand_round, cand_key
    # head 文本提取失败（事件侧或实时侧缺 sha）：退回幂等键同值命中。
    if cur_key and cand_key and cur_key == cand_key:
        return True, seq, head, cand_round, cand_key
    return False, seq, head, cand_round, cand_key


def evaluate_qa_review_dispatch(repo_key: str, pr_number, issue_number=None,
                                exclude_seq: int = 0, force: bool = False,
                                idempotency_key: str = "",
                                dispatch_payload: dict | None = None) -> dict:
    """QA 复审派发前门禁判定（Issue #5202：幂等键显式加入 round 维度）。

    返回 ``{action, reason, head_sha, round, last_qa_seq, last_qa_head_sha,
    last_qa_round, idempotency_key, last_qa_idempotency_key, idempotency_key_hit,
    last_qa_status, downstream_seq, downstream_status, blocking_seqs}``；
    ``action`` ∈ allow/dedupe/delay。

    幂等四元组 ``(repo, pr_number, head_sha, round)``：同四元组已有已完成 QA
    结论 → ``dedupe``；同 head 但上游幂等键轮次不同（r5→r6）→ 放行，无需
    ``force=true``。下游 coding running/queued 且本轮未命中同轮结论 → ``delay``，
    返回全部阻塞 seq 供排队/重试。状态读取/解析异常均 fail-open 并告警。
    """
    out = {"action": "allow", "reason": "", "head_sha": "", "round": 0,
           "last_qa_seq": 0, "last_qa_head_sha": "", "last_qa_round": 0,
           "idempotency_key": "", "last_qa_idempotency_key": "",
           "idempotency_key_hit": False, "last_qa_status": "",
           "downstream_seq": 0, "downstream_status": "",
           "blocking_seqs": []}
    _pr = _normalize_pr(pr_number)
    if not (repo_key and _pr):
        out["reason"] = REASON_NO_PR
        return out
    _cur_key = str(idempotency_key or "").strip()
    _payload = dispatch_payload if isinstance(dispatch_payload, dict) else {}
    _cur_round = event_round(_payload, _cur_key)
    out["idempotency_key"] = _cur_key
    out["round"] = _cur_round
    if force:
        out["reason"] = REASON_FORCE_BYPASS
        log.info(f"qa review guard: force bypass (repo={repo_key} pr=#{_pr})")
        return out
    try:
        from src.domains.runtime.event_store import (
            find_active_coding_event_by_pr, find_latest_qa_event_by_pr,
        )

        try:
            _exclude = int(exclude_seq or 0)
        except (TypeError, ValueError):
            _exclude = 0

        live_sha, live_reason = resolve_live_pr_head(repo_key, _pr)
        out["head_sha"] = live_sha

        latest = find_latest_qa_event_by_pr(repo_key, _pr)
        if latest:
            out["last_qa_seq"] = int(latest.get("seq") or 0)
            out["last_qa_head_sha"] = _event_head_sha(
                latest.get("payload") or {}, latest.get("result") or "",
                latest.get("summary") or "")
            out["last_qa_round"] = normalize_round(
                latest.get("round")) or event_round(
                    latest.get("payload") or {},
                    str(latest.get("idempotency_key") or ""),
                    latest.get("result") or "",
                    latest.get("summary") or "")
            out["last_qa_idempotency_key"] = event_idempotency_key(
                latest.get("payload") or {},
                str(latest.get("idempotency_key") or ""))
            out["last_qa_status"] = str(latest.get("status") or "")

        # 四元组判定：仅当最新事件的轮次已知（非 0）且与当前轮不同时，才取「同轮」
        # 最近事件，避免把更早的 r5→r6 合法新轮误判成已完成。最新事件无轮次
        # （last_qa_round==0，兼容旧历史事件）时退回最新事件，按 head 对齐去重——
        # 否则 find_latest_qa_event_by_pr(round=N) 会把无轮次的旧事件过滤成 {}，
        # 绕过同 head 已完成结论的去重（Issue #5202 QA 复审 Required）。
        _last_round = int(out["last_qa_round"] or 0)
        candidate = latest
        if _cur_round and _last_round and _last_round != _cur_round:
            candidate = find_latest_qa_event_by_pr(
                repo_key, _pr, round_number=_cur_round)

        _hit, _hit_seq, _hit_head, _hit_round, _hit_key = _candidate_dedupe(
            candidate, _cur_key, live_sha, _exclude)
        if (not _hit and _cur_key and latest
                and _hit_seq != int(latest.get("seq") or 0)):
            # 同轮查询未命中但最新事件幂等键相同（历史事件缺 round 字段）→
            # 仅按幂等键判重，不能按 head 判重（轮次已不同，head 可能仍相同）。
            _latest_key = event_idempotency_key(
                latest.get("payload") or {},
                str(latest.get("idempotency_key") or ""))
            _latest_seq = int(latest.get("seq") or 0)
            _latest_head = out["last_qa_head_sha"]
            _head_mismatch = bool(
                _latest_head and live_sha
                and not _sha_aligned(_latest_head, live_sha))
            if (_cur_key and _latest_key and _cur_key == _latest_key
                    and not _head_mismatch
                    and _is_completed(latest.get("status"))
                    and not (_exclude and _latest_seq == _exclude)):
                _hit = True
                _hit_seq = _latest_seq
                _hit_round = out["last_qa_round"]
                _hit_key = _latest_key
                _hit_head = _latest_head
        if (not _hit and _cur_round and _last_round
                and _cur_round < _last_round and latest
                and _is_completed(latest.get("status"))
                and out["last_qa_head_sha"] and live_sha
                and _sha_aligned(out["last_qa_head_sha"], live_sha)
                and not (_exclude and int(latest.get("seq") or 0) == _exclude)):
            # 陈旧低轮次键：同 head 已存在更高轮次完成结论 → 收敛为重复，禁止
            # 低轮新任务以更大 seq 覆盖下游「最新轮」结论（Issue #5202 QA 复审）。
            _hit = True
            _hit_seq = int(latest.get("seq") or 0)
            _hit_round = _last_round
            _hit_key = out["last_qa_idempotency_key"]
            _hit_head = out["last_qa_head_sha"]
        if _hit:
            out["action"] = "dedupe"
            out["reason"] = REASON_SAME_HEAD_DEDUPE
            out["idempotency_key_hit"] = bool(
                _cur_key and _hit_key and _cur_key == _hit_key)
            out["last_qa_seq"] = _hit_seq
            out["last_qa_round"] = _hit_round
            out["last_qa_idempotency_key"] = _hit_key
            if _hit_head:
                out["last_qa_head_sha"] = _hit_head
            return out

        if _cur_key and out["last_qa_idempotency_key"] == _cur_key:
            out["idempotency_key_hit"] = True

        _round_conflict = bool(
            _cur_round and out["last_qa_round"]
            and _cur_round > out["last_qa_round"])

        if not live_sha and not _cur_key:
            log.warning(f"qa review guard: live head unresolved "
                        f"(repo={repo_key} pr=#{_pr} reason={live_reason or '-'}); "
                        f"fail-open dispatch")
            out["reason"] = REASON_LIVE_HEAD_UNRESOLVED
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

        if not live_sha:
            log.warning(f"qa review guard: live head unresolved "
                        f"(repo={repo_key} pr=#{_pr} reason={live_reason or '-'}); "
                        f"fail-open dispatch")
            out["reason"] = REASON_LIVE_HEAD_UNRESOLVED
            return out

        if _round_conflict:
            out["reason"] = REASON_ROUND_CHANGED
        elif latest and not _is_completed(out["last_qa_status"]) \
                and out["last_qa_head_sha"] and _sha_aligned(out["last_qa_head_sha"], live_sha):
            out["reason"] = REASON_PRIOR_NOT_TERMINAL
        else:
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
    if int(gate.get("round") or 0):
        markers["_qa_review_round"] = int(gate.get("round") or 0)
    if int(gate.get("last_qa_round") or 0):
        markers["_qa_review_last_qa_round"] = int(gate.get("last_qa_round") or 0)
    _idem = str(gate.get("idempotency_key") or "").strip()
    if _idem:
        markers["_qa_review_idempotency_key"] = _idem
    if int(gate.get("last_qa_seq") or 0):
        markers["_qa_review_last_qa_seq"] = int(gate.get("last_qa_seq") or 0)
    if int(gate.get("downstream_seq") or 0):
        markers["_qa_review_downstream_seq"] = int(gate.get("downstream_seq") or 0)
    _blocking = sorted({int(s) for s in (gate.get("blocking_seqs") or [])
                        if int(s or 0) > 0})
    if _blocking:
        markers["_qa_review_blocking_seqs"] = _blocking
    return markers
