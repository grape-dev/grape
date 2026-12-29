from __future__ import annotations

import os
import threading
from collections import OrderedDict
from contextlib import contextmanager
from functools import wraps

from src.api.a2a_dispatch_idempotency import detect_comment_only_rectification
from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
    _sha_aligned, derive_reviewed_head_sha,
    event_idempotency_key, event_round, normalize_round, resolve_live_pr_head,
)
from src.kernel.config import log

REASON_FORCE_BYPASS = "force_bypass"
REASON_SAME_HEAD_DEDUPE = "qa_review_same_head_duplicate"
REASON_COMMENT_ONLY_RECTIFICATION = "qa_review_comment_only_rectification"
REASON_DOWNSTREAM_ACTIVE = "qa_review_downstream_coding_active"
REASON_HEAD_CHANGED = "qa_review_head_changed"
REASON_ROUND_CHANGED = "qa_review_round_changed"
REASON_PRIOR_NOT_TERMINAL = "qa_review_prior_not_terminal"
REASON_NO_PRIOR_REVIEW = "qa_review_no_prior_review"
REASON_NO_PR = "qa_review_no_pr"
REASON_LIVE_HEAD_UNRESOLVED = "live_head_unresolved_fail_open"
REASON_READ_FAIL_OPEN = "state_read_fail_open"
REASON_DEDUP_BY_REVIEWED_HEAD = "dedup_by_reviewed_head"

_QA_COMPLETED_STATUS = ("completed",)

_QA_DEDUPE_ANCHOR = "_grape_runtime_qa_dedupe_ancestor_undetermined_total"
_qa_dedupe_ancestor_undetermined_total = None
try:
    from src.domains.runtime.engine.obs_counter import register as _obs_register
    _qa_dedupe_ancestor_undetermined_total = _obs_register(
        _QA_DEDUPE_ANCHOR,
        "grape_runtime_qa_dedupe_ancestor_undetermined_total",
        "qa reviewed-head dedupe ancestor relation undetermined (issue #6821)")
except Exception as _e:
    log.warning(f"qa dedupe ancestor counter unavailable: {type(_e).__name__}: {_e}")


_ANCESTOR_MEMO_LIMIT = 128
_ancestor_memo_lock = threading.Lock()
_ancestor_memo_entries: OrderedDict = OrderedDict()
_ancestor_memo_token = 0
_ancestor_memo_local = threading.local()


def _active_memo_token() -> int:
    stack = getattr(_ancestor_memo_local, "stack", None)
    return int(stack[-1]) if stack else 0


@contextmanager
def dedupe_ancestor_memo_scope():
    global _ancestor_memo_token
    stack = getattr(_ancestor_memo_local, "stack", None)
    if stack is None:
        stack = []
        _ancestor_memo_local.stack = stack
    if stack:
        stack.append(stack[-1])
        try:
            yield stack[-1]
        finally:
            stack.pop()
        return
    with _ancestor_memo_lock:
        _ancestor_memo_token += 1
        token = _ancestor_memo_token
    stack.append(token)
    try:
        yield token
    finally:
        stack.pop()
        with _ancestor_memo_lock:
            stale = [key for key in _ancestor_memo_entries if key[0] == token]
            for key in stale:
                _ancestor_memo_entries.pop(key, None)


def ancestor_memo_scope(func):
    @wraps(func)
    def _wrapped(*args, **kwargs):
        with dedupe_ancestor_memo_scope():
            return func(*args, **kwargs)
    return _wrapped


def _ancestor_memo_get(key):
    with _ancestor_memo_lock:
        if key not in _ancestor_memo_entries:
            return False, None
        _ancestor_memo_entries.move_to_end(key)
        return True, _ancestor_memo_entries[key]


def _ancestor_memo_put(key, value) -> None:
    with _ancestor_memo_lock:
        if key in _ancestor_memo_entries:
            _ancestor_memo_entries.move_to_end(key)
        _ancestor_memo_entries[key] = value
        while len(_ancestor_memo_entries) > _ANCESTOR_MEMO_LIMIT:
            _ancestor_memo_entries.popitem(last=False)


def _bump_ancestor_undetermined() -> None:
    if _qa_dedupe_ancestor_undetermined_total is None:
        return
    try:
        _qa_dedupe_ancestor_undetermined_total.inc()
    except Exception as _e:
        log.debug(f"qa dedupe ancestor metric bump failed: {type(_e).__name__}: {_e}")


def _normalize_pr(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def _is_completed(status) -> bool:
    return str(status or "").strip() in _QA_COMPLETED_STATUS


def _candidate_dedupe(candidate: dict, cur_key: str, live_sha: str,
                      exclude_seq: int,
                      fallback_head: str = "") -> tuple[bool, int, str, int, str]:
    if not candidate:
        return False, 0, "", 0, ""
    seq = int(candidate.get("seq") or 0)
    if not _is_completed(candidate.get("status")):
        return False, 0, "", 0, ""
    if exclude_seq and seq == exclude_seq:
        return False, 0, "", 0, ""
    payload = candidate.get("payload") or {}
    head = derive_reviewed_head_sha(payload, candidate.get("result") or "",
                                    candidate.get("summary") or "")
    if not head and fallback_head:
        head = str(fallback_head).strip().lower()
    cand_key = str(candidate.get("idempotency_key") or "").strip()
    if not cand_key:
        cand_key = event_idempotency_key(payload)
    cand_round = normalize_round(candidate.get("round")) or event_round(
        payload, cand_key, candidate.get("result") or "",
        candidate.get("summary") or "")
    if head and live_sha:
        if _sha_aligned(head, live_sha):
            return True, seq, head, cand_round, cand_key
        return False, seq, head, cand_round, cand_key
    if cur_key and cand_key and cur_key == cand_key:
        return True, seq, head, cand_round, cand_key
    return False, seq, head, cand_round, cand_key


def _attach_inter_round_review_delta(
    out: dict,
    repo_dir: str,
    anchor: str,
    target_base_sha: str,
    delta_candidate: tuple[dict, str, str] | None,
) -> None:
    cur_base = (target_base_sha or "").strip().lower()
    if not (repo_dir and cur_base and delta_candidate is not None):
        return
    from src.domains.runtime.engine.pr_patch_equivalence import (
        evaluate_patch_equivalence,
    )
    evt, head, prev_base = delta_candidate
    eq = evaluate_patch_equivalence(
        repo_dir, prev_head=head, prev_base=prev_base,
        cur_head=anchor, cur_base=cur_base,
    )
    if eq.get("review_delta"):
        out["review_delta"] = eq["review_delta"]
        out["reviewed_head_sha"] = head
        out["covered_by_seq"] = int(evt.get("seq") or 0)
        out["exact_tree_match"] = bool(eq.get("exact_tree_match"))
        if eq.get("equivalence_kind"):
            out["equivalence_kind"] = str(eq["equivalence_kind"])


def evaluate_reviewed_head_dedupe(repo_key: str, pr_number, anchor_sha: str,
                                  exclude_seq: int = 0,
                                  repo_dir: str = "",
                                  round_number: int = 0,
                                  target_base_sha: str = "") -> dict:
    out = {"fold": False, "reason": "", "anchor_sha": "",
           "reviewed_head_sha": "", "covered_by_seq": 0, "anchor_source": ""}
    _pr = _normalize_pr(pr_number)
    _anchor = (anchor_sha or "").strip().lower()
    if not (repo_key and _pr and _anchor):
        return out
    out["anchor_sha"] = _anchor
    try:
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _exclude = 0
    _cur_round = normalize_round(round_number)
    try:
        from src.domains.runtime.event_store import find_completed_qa_events_by_pr
        events = find_completed_qa_events_by_pr(
            repo_key, _pr, exclude_seq=_exclude)
    except Exception as e:
        log.warning(f"qa review dedupe: completed event read failed "
                    f"(repo={repo_key} pr=#{_pr}): {e}")
        return out
    from src.domains.runtime.engine.branch_guard import _ancestor_relation
    from src.kernel.sha_snapshot import (
        SNAPSHOT_FIELD, SNAPSHOT_SOURCE_FIELD, SOURCE_API,
    )
    delta_candidate: tuple[dict, str, str] | None = None
    newest_head_seen = False
    _repo_dir_exists = bool(repo_dir and os.path.isdir(repo_dir))
    _rel_memo: dict[tuple[str, str], bool | None] = {}
    _scope_token = _active_memo_token()

    def _ancestor_for(_head: str, _anchor_sha_source: str):
        _k = (_anchor, _head)
        if _k in _rel_memo:
            return _rel_memo[_k]
        _memo_key = (_scope_token, repo_key, repo_dir or "", _anchor, _head)
        if _scope_token:
            _hit, _cached = _ancestor_memo_get(_memo_key)
            if _hit:
                _rel_memo[_k] = _cached
                return _cached
        _rel = _ancestor_relation(
            _anchor, _head, repo_dir, repo_key=repo_key,
            target=f"refs/pull/{_pr}/head")
        _rel_memo[_k] = _rel
        if _scope_token:
            _ancestor_memo_put(_memo_key, _rel)
        if _rel is None:
            log.warning(
                f"qa review dedupe: ancestor undetermined "
                f"repo_key={repo_key} pr_number={_pr} "
                f"anchor_sha_source={_anchor_sha_source} "
                f"repo_dir_exists={_repo_dir_exists} "
                f"anchor={_anchor[:12]} reviewed_head={_head[:12]}")
            _bump_ancestor_undetermined()
        return _rel
    for evt in events or []:
        evt_payload = evt.get("payload") or {}
        head = derive_reviewed_head_sha(
            evt_payload, evt.get("result") or "",
            evt.get("summary") or "")
        if not head:
            continue
        _evt_round = normalize_round(evt.get("round")) or event_round(
            evt_payload, str(evt.get("idempotency_key") or ""),
            evt.get("result") or "", evt.get("summary") or "")
        if not newest_head_seen:
            newest_head_seen = True
            _src = str(evt_payload.get(SNAPSHOT_SOURCE_FIELD) or "").strip().lower()
            if not evt_payload.get("target_base_sha_unresolved") and _src == SOURCE_API:
                prev_base = str(evt_payload.get(SNAPSHOT_FIELD) or "").strip().lower()
                if prev_base:
                    delta_candidate = (evt, head, prev_base)
        if _cur_round and _evt_round and _cur_round > _evt_round:
            continue
        if _sha_aligned(_anchor, head):
            out.update(fold=True, reason=REASON_DEDUP_BY_REVIEWED_HEAD,
                       reviewed_head_sha=head,
                       covered_by_seq=int(evt.get("seq") or 0))
            return out
        if repo_dir and _ancestor_for(head, "reviewed_event") is True:
            out.update(fold=True, reason=REASON_DEDUP_BY_REVIEWED_HEAD,
                       reviewed_head_sha=head,
                       covered_by_seq=int(evt.get("seq") or 0))
            return out
    # Issue #6859：仅当事件侧完全无记录（事件被清理 / 工作区重建后事件链缺失）时才用
    # 平台锚点补位——事件在场时按事件的轮次语义判定，锚点无轮次不足以区分 r5→r6 合法
    # 新轮，不能越过事件侧折叠。锚点保存最近被审 head，本次派发锚点是其同一提交或祖先
    # 即视为已审，避免同 head 重复派发静默退化为全量审查。带显式轮次的派发在事件缺失时
    # 同样无法与锚点比对轮次，fail-open 放行并留日志，避免把合法新轮不可逆地折叠掉。
    if not events:
        if _cur_round:
            log.info(f"qa review dedupe: skip platform anchor fallback "
                     f"(round={_cur_round}, no completed events to compare; "
                     f"fail-open) repo={repo_key} pr=#{_pr}")
            return out
        try:
            from src.domains.runtime.pr_review_anchor import (
                SOURCE_PLATFORM,
                read_anchor as _read_pr_anchor,
            )
            _pa = _read_pr_anchor(repo_key, _pr)
        except Exception as e:  # noqa: BLE001 - 锚点读取失败 fail-open 派发
            log.warning(f"qa review dedupe: platform anchor read failed "
                        f"(repo={repo_key} pr=#{_pr}): {e}")
            _pa = None
        if _pa and _pa.get("reviewed_head_sha"):
            _pa_head = str(_pa.get("reviewed_head_sha") or "").strip().lower()
            if _sha_aligned(_anchor, _pa_head) or (
                    repo_dir and _ancestor_for(
                        _pa_head,
                        str(_pa.get("anchor_source") or SOURCE_PLATFORM)) is True):
                out.update(fold=True, reason=REASON_DEDUP_BY_REVIEWED_HEAD,
                           reviewed_head_sha=_pa_head, covered_by_seq=0,
                           anchor_source=str(
                               _pa.get("anchor_source") or SOURCE_PLATFORM))
                return out
    _attach_inter_round_review_delta(
        out, repo_dir, _anchor, target_base_sha, delta_candidate
    )
    return out


def evaluate_qa_review_dispatch(repo_key: str, pr_number, issue_number=None,
                                exclude_seq: int = 0, force: bool = False,
                                idempotency_key: str = "",
                                dispatch_payload: dict | None = None) -> dict:
    out = {"action": "allow", "reason": "", "head_sha": "", "round": 0,
           "last_qa_seq": 0, "last_qa_head_sha": "", "last_qa_round": 0,
           "idempotency_key": "", "last_qa_idempotency_key": "",
           "idempotency_key_hit": False, "last_qa_status": "",
           "downstream_seq": 0, "downstream_status": "",
           "blocking_seqs": [], "rectification_source": "",
           "anchor_source": ""}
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
        if not live_sha:
            # 解析失败不得退回历史/请求 head 判重，否则返工复测被误折叠；
            # fail-open 放行并落 reason 供审计。
            log.warning(f"qa review guard: live head unresolved "
                        f"(repo={repo_key} pr=#{_pr} reason={live_reason or '-'}); "
                        f"fail-open dispatch")
            out["reason"] = REASON_LIVE_HEAD_UNRESOLVED
            return out

        latest = find_latest_qa_event_by_pr(repo_key, _pr)
        if latest:
            out["last_qa_seq"] = int(latest.get("seq") or 0)
            out["last_qa_head_sha"] = derive_reviewed_head_sha(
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

        # Issue #6859：事件侧缺失被审 head 时（工作区重建 / 历史事件无回写），复评锚点
        # 优先读平台表、缺失回退 PR [QA Agent] 评论，回填 last_qa_head_sha 供判重并
        # 记录 anchor_source 供审计。
        _event_head = out["last_qa_head_sha"]
        _anchor_head = ""
        if not out["last_qa_head_sha"]:
            try:
                from src.domains.runtime.pr_review_anchor import resolve_reviewed_head
                _ra = resolve_reviewed_head(repo_key, _pr)
            except Exception as e:  # noqa: BLE001 - 锚点解析失败不阻断门禁
                log.warning(f"qa review guard: resolve reviewed anchor failed "
                            f"(repo={repo_key} pr=#{_pr}): {e}")
                _ra = {}
            if _ra.get("reviewed_head_sha"):
                _anchor_head = str(_ra.get("reviewed_head_sha") or "").strip().lower()
                out["last_qa_head_sha"] = _anchor_head
                out["anchor_source"] = str(_ra.get("anchor_source") or "")

        _last_round = int(out["last_qa_round"] or 0)
        # 四元组判定：仅当最新事件的轮次已知（非 0）且与当前轮不同时，才取「同轮」
        # 最近事件，避免把更早的 r5→r6 合法新轮误判成已完成。最新事件无轮次
        # （last_qa_round==0，兼容旧历史事件）时退回最新事件，按 head 对齐去重——
        # 否则 find_latest_qa_event_by_pr(round=N) 会把无轮次的旧事件过滤成 {}，
        # 绕过同 head 已完成结论的去重（Issue #5202 QA 复审 Required）。
        _last_round = int(out["last_qa_round"] or 0)
        # 显式轮次遇到最新事件无轮次（last_qa_round==0）时，锚点没有轮次可比，
        # 不进入去重 fallback（_anchor_dedupe 置空）：last_qa_head_sha 与
        # anchor_source 仍保留供响应与审计，仅不据锚点折叠同 head 的新轮。
        _anchor_dedupe = _anchor_head if (not _cur_round or _last_round) else ""
        candidate = latest
        if _cur_round and _last_round and _last_round != _cur_round:
            candidate = find_latest_qa_event_by_pr(
                repo_key, _pr, round_number=_cur_round)

        _hit, _hit_seq, _hit_head, _hit_round, _hit_key = _candidate_dedupe(
            candidate, _cur_key, live_sha, _exclude, fallback_head=_anchor_dedupe)
        if (not _hit and not latest and _anchor_dedupe and not _cur_round
                and live_sha and _sha_aligned(_anchor_dedupe, live_sha)):
            # 事件链缺失且本次无显式轮次：平台锚点已覆盖当前 head → 按同 head 重复折叠。
            _hit = True
            _hit_seq = 0
            _hit_head = _anchor_dedupe
            _hit_round = 0
            _hit_key = ""
        if (not _hit and _cur_key and latest
                and _hit_seq != int(latest.get("seq") or 0)):
            _latest_key = event_idempotency_key(
                latest.get("payload") or {},
                str(latest.get("idempotency_key") or ""))
            _latest_seq = int(latest.get("seq") or 0)
            _latest_head = _event_head or _anchor_dedupe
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
        _stale_low_round = False
        if (not _hit and _cur_round and _last_round
                and _cur_round < _last_round and latest
                and _is_completed(latest.get("status"))
                and out["last_qa_head_sha"] and live_sha
                and _sha_aligned(out["last_qa_head_sha"], live_sha)
                and not (_exclude and int(latest.get("seq") or 0) == _exclude)):
            _hit = True
            _stale_low_round = True
            _hit_seq = int(latest.get("seq") or 0)
            _hit_round = _last_round
            _hit_key = out["last_qa_idempotency_key"]
            _hit_head = out["last_qa_head_sha"]
        _rect_source = ""
        if _hit:
            out["last_qa_seq"] = _hit_seq
            out["last_qa_round"] = _hit_round
            out["last_qa_idempotency_key"] = _hit_key
            if _hit_head:
                out["last_qa_head_sha"] = _hit_head
            _idem_hit = bool(_cur_key and _hit_key and _cur_key == _hit_key)
            if not _stale_low_round and not _idem_hit:
                _rect_source = detect_comment_only_rectification(_payload)
            if not _rect_source:
                out["action"] = "dedupe"
                out["reason"] = REASON_SAME_HEAD_DEDUPE
                out["idempotency_key_hit"] = _idem_hit
                return out
            out["rectification_source"] = _rect_source
            log.info(f"qa review guard: comment-only rectification allowed "
                     f"(repo={repo_key} pr=#{_pr} source={_rect_source})")

        if _cur_key and out["last_qa_idempotency_key"] == _cur_key:
            out["idempotency_key_hit"] = True

        _round_conflict = bool(
            _cur_round and out["last_qa_round"]
            and _cur_round > out["last_qa_round"])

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

        if _rect_source:
            out["reason"] = REASON_COMMENT_ONLY_RECTIFICATION
        elif _round_conflict:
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
    if not isinstance(gate, dict):
        return {}
    action = str(gate.get("action") or "")
    if action not in ("allow", "dedupe", "delay"):
        return {}
    markers = {"_qa_review_gate_action": action,
               "_qa_review_gate_reason": str(gate.get("reason") or ""),
               "_qa_review_head_sha": str(gate.get("head_sha") or "")}
    _rect = str(gate.get("rectification_source") or "").strip()
    if _rect:
        markers["_qa_review_rectification_source"] = _rect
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
    _anchor_source = str(gate.get("anchor_source") or "").strip()
    if _anchor_source:
        markers["_qa_review_anchor_source"] = _anchor_source
    return markers
