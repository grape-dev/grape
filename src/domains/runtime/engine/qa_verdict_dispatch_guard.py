from __future__ import annotations

import re

from src.api.pipeline_constants import (
    NO_CODE_CHANGE_RE as _NO_CODE_CHANGE_RE,
    QA_INFRA_ERROR_RETRY_REASON,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_PASS_WITH_MUSTFIX,
    QA_VERDICT_POLICY_BLOCKED,
)
from src.kernel.config import log
from src.kernel.issue_ident import normalize_issue_ident
from src.kernel.pr_scope import normalize_pr_number
from src.kernel.sha_snapshot import MIN_SHA_LEN as _MIN_SHA_LEN

REASON_VERDICT_ALIGNED = "qa_verdict_head_aligned"
REASON_VERDICT_DUPLICATE = "qa_verdict_duplicate"
REASON_PROCEDURE_DISPATCH = "qa_verdict_procedure_dispatch"
REASON_VERDICT_SUPERSEDED = "qa_verdict_superseded_dispatch"
REASON_VERDICT_MUSTFIX_UNRESOLVED = "qa_verdict_mustfix_unresolved"
REASON_VERDICT_MUSTFIX_DUPLICATE = "qa_verdict_mustfix_duplicate"
# Issue #7686：QA pass 且 head 对齐时，基线侧证据（base sha 前进 / mergeable 或
# conflict_passed 变为 false）变化 → 视为新证据，放行一次冲突同步派发。
REASON_BASELINE_EVIDENCE_CHANGED = "qa_verdict_baseline_changed_dispatch"
# 同一基线侧证据（pr + head + base sha + mergeable + conflict_passed）已派发过 →
# 幂等去重，避免基线证据重复触发无限冲突同步。
REASON_BASELINE_EVIDENCE_DUPLICATE = "qa_verdict_baseline_evidence_duplicate"

_PROCEDURE_INTENT_FIELDS = (
    "task_kind", "task_type", "intent", "dispatch_intent", "change_kind",
    "_dispatch_intent",
)
_PROCEDURE_INTENT_VALUES = frozenset({
    "procedure", "ops", "operation", "housekeeping", "maintenance",
    "rebase", "squash", "no_code_change", "no-code-change",
    "baseline_sync", "git_housekeeping",
})
_PROCEDURE_TEXT_FIELDS = (
    "context", "message", "summary", "description", "intent_text",
)
_PROCEDURE_OP_RE = re.compile(
    r"\b(?:rebase|squash|baseline[ _-]?sync|merge[ _-]?baseline|housekeeping)\b"
    r"|变基|压合|压栈|合并基线|基线同步|纯工序|工序类|流程类|门禁维护",
    re.IGNORECASE,
)
REASON_INFRA_ERROR_RETRY = QA_INFRA_ERROR_RETRY_REASON
REASON_POLICY_BLOCKED = "qa_policy_blocked"
REASON_VERDICT_INCONCLUSIVE = "qa_verdict_inconclusive"

_QA_VERDICT_GUARD_ANCHOR = "_grape_runtime_qa_verdict_guard_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception as _anchor_e:
        log.debug(f"obs counter anchor unavailable: {type(_anchor_e).__name__}: {_anchor_e}")
    return _counter


_qa_verdict_guard_total = None
try:
    _qa_verdict_guard_total = _obs_counter(
        _QA_VERDICT_GUARD_ANCHOR,
        "grape_runtime_qa_verdict_guard_total",
        "qa verdict dispatch guard decisions by action and reason (issue #5034)",
        ["action", "reason"])
except Exception as _e:
    _qa_verdict_guard_total = None
    log.warning(f"qa verdict guard counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_guard_inc(action: str, reason: str) -> None:
    if _qa_verdict_guard_total is not None:
        try:
            _qa_verdict_guard_total.labels(action=action, reason=reason or "noop").inc()
        except Exception:
            log.warning("qa verdict guard metric bump failed")


_SHA_TEXT_RE = re.compile(
    r"\b(?:commit|head(?:\s*sha)?|sha|被审\s*head)\s*[:=]?\s*([0-9a-f]{7,64})\b",
    re.IGNORECASE,
)
_REVIEWED_HEAD_FIELDS = ("reviewed_head_sha", "_reviewed_head_sha")
# ``delivery_sha`` 是派发瞬间对齐的交付 head，只登记、不参与「已审」判定：队列
# 延迟 drain 或 head 前移会让它偏离实际检出审查的提交，据此判已审会误折叠新 head。
_REVIEWED_HEAD_FALLBACK_FIELDS = ("_review_head_sha", "review_head_sha",
                                  "head_sha", "_pr_sub_head_sha")
_HEAD_FIELDS = ("delivery_sha",) + _REVIEWED_HEAD_FALLBACK_FIELDS
# 执行侧锚点观测（review_anchor）：``actual_sha`` 是漂移切换后的最终被审 head。
_REVIEWED_OBS_KEYS = ("_anchor_drift", "_anchor_redispatch")
_REVIEWED_HEAD_TEXT_RE = re.compile(
    r"被审\s*head(?:\s*sha)?\s*[:=]?\s*([0-9a-f]{7,64})",
    re.IGNORECASE)
_LIVE_HEAD_ATTEMPTS = 3

_DISPATCH_HEAD_ANCHOR_FIELDS = (
    "_worktree_head_sha", "worktree_head_sha",
    "head_sha", "_head_sha",
    "delivery_sha", "_delivery_sha",
)
_ADOPTED_TIP_FIELDS = ("adopted_tip_sha", "_adopted_tip_sha",
                       "adopted_tip", "_adopted_tip")
_PUSHED_COMMIT_FIELDS = ("pushed_commit_sha", "_pushed_commit_sha",
                         "pushed_commit", "_pushed_commit")

REASON_HEAD_ANCHOR_ALIGNED = "head_anchor_aligned_reanchor"
REASON_HEAD_ANCHOR_MISMATCH = "head_anchor_mismatch_fail_open"
REANCHOR_FIELD = "head_sha"


def _normalize_pr(pr_number) -> str:
    return normalize_pr_number(pr_number)


def _payload_issue_number(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    from src.domains.runtime.event_store import _payload_issue_number as _extract
    return _extract(payload)


def _sha_aligned(a: str, b: str) -> bool:
    from src.kernel.sha_snapshot import same_commit
    return same_commit(a, b)


def extract_sha_from_text(*texts) -> str:
    for text in texts:
        if not text:
            continue
        try:
            m = _SHA_TEXT_RE.search(str(text))
        except Exception:
            m = None
        if m:
            return m.group(1).lower()
    return ""


def _valid_sha(value) -> str:
    val = str(value or "").strip().lower()
    return val if len(val) >= _MIN_SHA_LEN else ""


def _head_field_sha(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in _HEAD_FIELDS:
        val = _valid_sha(payload.get(key))
        if val:
            return val
    return ""


def _reviewed_fallback_head_sha(payload: dict) -> str:
    """旧事件缺 ``reviewed_head_sha`` 时的已审 head 兜底；``delivery_sha`` 不参与。"""
    if not isinstance(payload, dict):
        return ""
    for key in _REVIEWED_HEAD_FALLBACK_FIELDS:
        val = _valid_sha(payload.get(key))
        if val:
            return val
    return ""


def recorded_reviewed_head_sha(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in _REVIEWED_HEAD_FIELDS:
        val = _valid_sha(payload.get(key))
        if val:
            return val
    for key in _REVIEWED_OBS_KEYS:
        obs = payload.get(key)
        if isinstance(obs, dict):
            val = _valid_sha(obs.get("actual_sha"))
            if val:
                return val
    return ""


def _reviewed_head_from_text(*texts) -> str:
    for text in texts:
        if not text:
            continue
        try:
            m = _REVIEWED_HEAD_TEXT_RE.search(str(text))
        except Exception:
            m = None
        if m:
            return _valid_sha(m.group(1))
    return ""


def derive_reviewed_head_sha(payload: dict, result: str = "",
                             summary: str = "") -> str:
    """推导事件实际审查的 head：回写字段/锚点观测 → 结论文本 → 旧事件 head 兜底。

    Issue #6675：结论文本优先于派发锚点，覆盖「运行中漂移但未落观测」的兜底。
    ``delivery_sha`` 只登记交付，不进入已审推导（Issue #7490）；旧事件回退到
    非交付 head 字段，保持可读。
    """
    recorded = recorded_reviewed_head_sha(payload)
    if recorded:
        return recorded
    text_sha = _reviewed_head_from_text(result, summary)
    if text_sha:
        return text_sha
    return _reviewed_fallback_head_sha(payload)


def derive_completion_reviewed_head_sha(payload: dict, result: str = "",
                                        summary: str = "") -> str:
    """完成时回写的已审 head：只取实审锚点或结论文本。

    派发锚点（``delivery_sha``/``_review_head_sha`` 等）记录的是派发瞬间 live
    head，不是实际检出审查的提交；把它持久化为 ``reviewed_head_sha`` 会让后续
    同一 head 的返工复测被误判「已审」，故完成回写不采用任何派发锚点。
    """
    return recorded_reviewed_head_sha(payload) or _reviewed_head_from_text(
        result, summary)


def _event_head_sha(payload: dict, result: str = "", summary: str = "") -> str:
    """事件自身的权威 head（派发/交付锚点优先），用于 verdict 对齐等通用场景。

    「实际已审 head」走 ``derive_reviewed_head_sha``；本函数保留 ``delivery_sha``
    以覆盖 context 正文里过期的 head（Issue #6389）。
    """
    if isinstance(payload, dict):
        recorded = recorded_reviewed_head_sha(payload)
        if recorded:
            return recorded
        field_head = _head_field_sha(payload)
        if field_head:
            return field_head
        pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
        if isinstance(pr_obj, dict):
            head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
            val = _valid_sha(head.get("sha") or pr_obj.get("sha"))
            if val:
                return val
        ctx = str(payload.get("context") or "")
        sha = extract_sha_from_text(ctx)
        if sha:
            return sha
    return extract_sha_from_text(result, summary)


_QA_ROUND_KEY_RE = re.compile(r"qa[-_]?r(\d+)", re.IGNORECASE)
_ROUND_FIELDS = ("_qa_review_round", "round", "qa_round", "_qa_round",
                 "review_round", "_review_round", "round_number")


def normalize_round(value) -> int:
    try:
        _v = int(str(value or "").strip())
    except (TypeError, ValueError):
        return 0
    return _v if _v > 0 else 0


def extract_round_from_text(*texts) -> int:
    for text in texts:
        if not text:
            continue
        try:
            m = _QA_ROUND_KEY_RE.search(str(text))
        except Exception:
            m = None
        if m:
            return normalize_round(m.group(1))
    return 0


def event_idempotency_key(payload: dict, *fallbacks) -> str:
    if isinstance(payload, dict):
        for key in ("_qa_review_idempotency_key", "idempotency_key", "_idempotency_key"):
            val = str(payload.get(key) or "").strip()
            if val:
                return val
    for fb in fallbacks:
        val = str(fb or "").strip()
        if val:
            return val
    return ""


def event_round(payload: dict, idempotency_key: str = "",
                result: str = "", summary: str = "") -> int:
    if isinstance(payload, dict):
        for key in _ROUND_FIELDS:
            _val = normalize_round(payload.get(key))
            if _val:
                return _val
    _key = event_idempotency_key(payload, idempotency_key)
    _round = extract_round_from_text(_key)
    if _round:
        return _round
    if isinstance(payload, dict):
        _round = extract_round_from_text(payload.get("context"))
        if _round:
            return _round
    return extract_round_from_text(result, summary)


def _first_sha_field(payload: dict, fields) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return "", ""
    for key in fields:
        val = str(payload.get(key) or "").strip().lower()
        if len(val) >= _MIN_SHA_LEN:
            return val, key
    return "", ""


def dispatch_head_anchor(payload: dict) -> tuple[str, str]:
    return _first_sha_field(payload, _DISPATCH_HEAD_ANCHOR_FIELDS)


def diagnostic_transfer_shas(payload: dict) -> dict:
    adopted, _ = _first_sha_field(payload, _ADOPTED_TIP_FIELDS)
    pushed, _ = _first_sha_field(payload, _PUSHED_COMMIT_FIELDS)
    return {"adopted_tip_sha": adopted, "pushed_commit_sha": pushed}


def pr_review_meta_from_payload(payload: dict) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return "", ""
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if not isinstance(pr_obj, dict):
        pr_obj = {}
    obj_attrs = payload.get("object_attributes") or {}
    if not isinstance(obj_attrs, dict):
        obj_attrs = {}
    noteable = str(obj_attrs.get("noteable_type") or "").strip().lower()
    is_note_on_mr = noteable in ("mergerequest", "merge_request",
                                 "pullrequest", "pull_request")
    pr_number = str(pr_obj.get("number") or pr_obj.get("iid") or "").strip().lstrip("#")
    if not pr_number and is_note_on_mr:
        pr_number = str(obj_attrs.get("noteable_iid") or "").strip().lstrip("#")
    if not pr_number and not is_note_on_mr:
        pr_number = str(obj_attrs.get("iid") or obj_attrs.get("number") or "").strip().lstrip("#")
    head_obj = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
    head_sha = str(head_obj.get("sha") or pr_obj.get("sha") or "").strip().lower()
    if not head_sha and isinstance(obj_attrs.get("last_commit"), dict):
        head_sha = str(obj_attrs["last_commit"].get("id") or "").strip().lower()
    return pr_number, head_sha


def ensure_pr_review_meta(payload: dict) -> dict:
    out = dict(payload) if isinstance(payload, dict) else {}
    pr_number, head_sha = pr_review_meta_from_payload(out)
    obj_attrs = out.get("object_attributes")
    noteable = (str(obj_attrs.get("noteable_type") or "").strip().lower()
                if isinstance(obj_attrs, dict) else "")
    is_note_on_mr = noteable in ("mergerequest", "merge_request",
                                 "pullrequest", "pull_request")
    if pr_number and (is_note_on_mr or not str(out.get("pr_number") or "").strip()):
        out["pr_number"] = pr_number
    if head_sha and not any(str(out.get(_k) or "").strip()
                            for _k in ("_review_head_sha", "review_head_sha")):
        out["_review_head_sha"] = head_sha
    return out


def latest_qa_verdict(repo_key: str, pr_number, issue_number=None) -> dict:
    info, _error = read_latest_qa_verdict(repo_key, pr_number,
                                          issue_number=issue_number)
    return info


def read_latest_qa_verdict(repo_key: str, pr_number,
                           issue_number=None) -> tuple[dict, str]:
    _pr = _normalize_pr(pr_number)
    if not _pr:
        _issue = normalize_issue_ident(issue_number) or "-"
        log.info(f"qa verdict guard: skipped=no_pr (repo={repo_key or '-'} "
                 f"issue=#{_issue}); no PR to align")
        return {}, ""
    if not repo_key:
        log.info("qa verdict guard: skipped=no_repo; no repo to look up verdict")
        return {}, ""
    try:
        from src.domains.runtime.event_store import find_latest_qa_event_by_pr

        evt = find_latest_qa_event_by_pr(
            repo_key, _pr, issue_number=issue_number)
        if not evt:
            return {}, ""
        from src.domains.runtime.qa_gate import (
            evaluate_dispatch_qa_conclusion,
        )

        payload = evt.get("payload") or {}
        result = evt.get("result") or ""
        summary = evt.get("summary") or ""
        structured = evt.get("structured")
        _eval = evaluate_dispatch_qa_conclusion(
            evt.get("status") or "", result, structured,
            failure_info=evt.get("failure_info"),
            exit_code=evt.get("exit_code"), duration=evt.get("duration"))
        verdict = _eval.get("verdict") or "unknown"
        conclusive = bool(_eval.get("conclusive", True))
        conclusion = ""
        if isinstance(structured, dict):
            conclusion = str(structured.get("conclusion") or "").strip()
        if conclusive and not conclusion:
            conclusion = result.strip()
        _idem_key = event_idempotency_key(payload, evt.get("idempotency_key") or "")
        from src.kernel.sha_snapshot import target_base_sha_from_payload
        info = {
            "seq": int(evt.get("seq") or 0),
            "status": evt.get("status") or "",
            "verdict": verdict,
            "conclusion": conclusion,
            "head_sha": _event_head_sha(payload, result, summary),
            "base_sha": target_base_sha_from_payload(payload),
            "pr_number": _pr,
            "issue_number": _payload_issue_number(payload),
            "created_at": str(evt.get("created_at") or ""),
            "round": event_round(payload, _idem_key, result, summary),
            "idempotency_key": _idem_key,
            "mustfix_unresolved": int(_eval.get("mustfix_unresolved") or 0),
            "mustfix_summary": str(_eval.get("mustfix_summary") or ""),
            "conclusive": conclusive,
            "evidence_basis": str(_eval.get("basis") or ""),
            "evidence_source": str(_eval.get("source") or ""),
        }
        if verdict == QA_VERDICT_INFRA_ERROR:
            _infra = _eval.get("infra") or {}
            info.update(infra_cause=_infra.get("cause") or "",
                        infra_signal=_infra.get("signal") or "",
                        infra_duration=_infra.get("duration"),
                        infra_reason_code=_infra.get("reason_code") or "")
        return info, ""
    except Exception as e:
        log.warning(f"qa verdict guard: latest verdict read failed "
                    f"({repo_key}/#{_pr}): {e}")
        return {}, f"{type(e).__name__}: {e}"


def resolve_live_pr_head(repo_key: str, pr_number) -> tuple[str, str]:
    try:
        from src.domains.runtime.engine.repogit import resolve_pr_head_from_api

        out = resolve_pr_head_from_api(repo_key, pr_number,
                                       attempts=_LIVE_HEAD_ATTEMPTS)
        return str((out or {}).get("sha") or "").strip(), str((out or {}).get("reason") or "")
    except Exception as e:
        log.warning(f"qa verdict guard: live pr head read failed "
                    f"({repo_key}/#{pr_number}): {e}")
        return "", f"pr_query_failed: {e}"


def _tri_bool(value):
    """把基线证据布尔归一为 True/False/None（未知），None 表示证据不可得。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no"):
        return False
    return None


def resolve_live_pr_baseline(repo_key: str, pr_number) -> dict:
    """读取 PR 当前基线侧证据（Issue #7686）。

    返回 ``{head_sha, base_sha, mergeable, conflict_passed, reason}``；任一字段缺失
    保持空串/None，由判定侧按「证据不可得则保守拦截」处理，绝不 fail-open。
    """
    try:
        from src.domains.runtime.engine.repogit import resolve_pr_head_from_api

        out = resolve_pr_head_from_api(
            repo_key, pr_number, attempts=_LIVE_HEAD_ATTEMPTS, with_base=True) or {}
        return {
            "head_sha": str(out.get("sha") or "").strip(),
            "base_sha": str(out.get("base_sha") or "").strip(),
            "mergeable": _tri_bool(out.get("mergeable")),
            "conflict_passed": _tri_bool(out.get("conflict_passed")),
            "reason": str(out.get("reason") or ""),
        }
    except Exception as e:
        log.warning(f"qa verdict guard: live pr baseline read failed "
                    f"({repo_key}/#{pr_number}): {e}")
        return {"head_sha": "", "base_sha": "", "mergeable": None,
                "conflict_passed": None, "reason": f"baseline_query_failed: {e}"}


def baseline_change_evidence(verdict_base_sha: str, live_base_sha: str,
                             mergeable, conflict_passed) -> str:
    """归一基线侧变化证据；无变化或证据全不可得返回空串。

    变化判据与 Issue #7686 一致：base sha 前进（相对 verdict 快照），或
    ``mergeable`` / ``conflict_passed`` 变为 false。三者皆缺失视为证据不可得，
    调用方据此保持原「head 对齐」拦截，不做 fail-open 放行。
    """
    evidence = []
    _vbase = str(verdict_base_sha or "").strip()
    _lbase = str(live_base_sha or "").strip()
    if _vbase and _lbase and not _sha_aligned(_vbase, _lbase):
        evidence.append("base_sha_advanced")
    if mergeable is False:
        evidence.append("mergeable_false")
    if conflict_passed is False:
        evidence.append("conflict_passed_false")
    return ",".join(evidence)


def build_baseline_changed_context(verdict_info: dict, live_head: str,
                                   live_base_sha: str, evidence: str,
                                   mergeable, conflict_passed) -> str:
    """冲突同步派发交给 coding 的基线证据上下文（供回执审计与复现）。"""
    info = verdict_info or {}
    parts = [
        f"PR #{info.get('pr_number') or ''} QA verdict={info.get('verdict') or ''} "
        f"(seq={info.get('seq') or 0}) head 未变（head_sha={live_head or '-'}），"
        f"但基线侧证据变化（{evidence or '-'}）。",
        f"verdict_base_sha={info.get('base_sha') or '-'} "
        f"live_base_sha={live_base_sha or '-'} "
        f"mergeable={mergeable if mergeable is not None else '-'} "
        f"conflict_passed={conflict_passed if conflict_passed is not None else '-'}。",
        "请按当前基线做一次冲突/基线同步（rebase/merge），无需重新走代码审查修复。",
    ]
    return "\n".join(parts)


def build_fresh_coding_context(verdict_info: dict, live_head: str = "",
                               original_context: str = "") -> str:
    info = verdict_info or {}
    conclusion = str(info.get("conclusion") or "").strip()
    if not conclusion:
        return ""
    verdict = str(info.get("verdict") or "").strip()
    head = str(info.get("head_sha") or "").strip()
    live = str(live_head or "").strip()
    _round = int(info.get("round") or 0)
    parts = [f"PR #{info.get('pr_number') or ''} 最新一轮 QA verdict"
             f"（seq={info.get('seq') or 0}, verdict={verdict or 'unknown'}, "
             f"round={_round or '-'}, "
             f"head_sha={head or live or '-'}）：{conclusion}"]
    _mustfix = int(info.get("mustfix_unresolved") or 0)
    if _mustfix > 0:
        _summary = str(info.get("mustfix_summary") or "").strip()
        parts.append(f"未闭环必修 {_mustfix} 项（本轮 {_round or '-'} 轮，"
                     f"head={head or live or '-'}）"
                     + (f"：{_summary}" if _summary else ""))
    if live and head and not _sha_aligned(head, live):
        parts.append(f"注意：PR 当前 head sha={live}，与上述 verdict 依据的 head 不一致。")
    _orig = str(original_context or "").strip()
    if verdict != "fail" and _orig and _orig not in conclusion:
        parts.append(f"调用方上下文：{_orig}")
    return "\n".join(parts)


def _conclusion_text_of(event: dict) -> str:
    structured = event.get("structured")
    if isinstance(structured, dict):
        _c = str(structured.get("conclusion") or "").strip()
        if _c:
            return _c
    return str(event.get("result") or "").strip()


def _created_at_not_earlier(new_value, old_value) -> bool:
    if not (new_value and old_value):
        return True
    try:
        from datetime import datetime

        from src.kernel.time_utils import normalize_event_time

        def _parse(raw):
            return datetime.fromisoformat(
                str(normalize_event_time(raw)).replace("Z", "+00:00").replace(" ", "T"))

        return _parse(new_value) >= _parse(old_value)
    except Exception:
        return True


def newer_conclusion_overriding_pass(repo_key: str, pr_number, anchor: dict,
                                     live_head: str) -> dict:
    from src.domains.runtime.qa_gate import count_unresolved_required, evaluate_qa_conclusion
    from src.domains.runtime.event_store import find_qa_events_after_seq_by_pr

    events = find_qa_events_after_seq_by_pr(
        repo_key, pr_number, int(anchor.get("seq") or 0))
    if not events:
        return {}
    newest = events[0]
    payload = newest.get("payload") or {}
    result = newest.get("result") or ""
    summary = newest.get("summary") or ""
    structured = newest.get("structured")
    head = _event_head_sha(payload, result, summary)
    if not head or not _sha_aligned(head, live_head):
        return {}
    if not _created_at_not_earlier(newest.get("created_at"), anchor.get("created_at")):
        return {}
    _eval = evaluate_qa_conclusion(
        newest.get("status") or "", result, structured,
        failure_info=newest.get("failure_info"),
        exit_code=newest.get("exit_code"), duration=newest.get("duration"))
    verdict = str(_eval.get("verdict") or "unknown")
    if verdict not in ("pass", QA_VERDICT_PASS_WITH_MUSTFIX, "fail"):
        return {}
    conclusion = _conclusion_text_of(newest)
    required = int(_eval.get("mustfix_unresolved") or 0)
    if required <= 0:
        required = count_unresolved_required(conclusion)
    if verdict == "pass" and required <= 0:
        return {}
    return {"seq": int(newest.get("seq") or 0),
            "verdict": verdict,
            "head_sha": head,
            "created_at": str(newest.get("created_at") or ""),
            "issue_number": _payload_issue_number(payload),
            "pr_number": _normalize_pr(pr_number),
            "conclusion": conclusion,
            "required_count": required,
            "mustfix_unresolved": required,
            "mustfix_summary": str(_eval.get("mustfix_summary") or "")}


def build_superseded_coding_context(new_info: dict, anchor: dict,
                                    live_head: str = "") -> str:
    info = new_info or {}
    old = anchor or {}
    seq = int(info.get("seq") or 0)
    verdict = str(info.get("verdict") or "unknown")
    head = str(info.get("head_sha") or "")
    conclusion = str(info.get("conclusion") or "").strip()
    required = int(info.get("required_count") or 0)
    parts = [f"PR #{info.get('pr_number') or ''} QA 复审新结论覆盖前次 pass"
             f"（旧 pass seq={int(old.get('seq') or 0)} "
             f"head_sha={str(old.get('head_sha') or '') or '-'}；"
             f"新结论 seq={seq} verdict={verdict} "
             f"head_sha={head or live_head or '-'}）：{conclusion}"]
    if required > 0:
        parts.append(f"新结论含未解决 Required {required} 项，请按上述条目完成整改。")
    return "\n".join(parts)


def detect_procedure_intent(dispatch_payload: dict) -> str:
    if not isinstance(dispatch_payload, dict):
        return ""
    for key in _PROCEDURE_INTENT_FIELDS:
        val = str(dispatch_payload.get(key) or "").strip().lower()
        if val.replace("-", "_") in _PROCEDURE_INTENT_VALUES:
            return f"explicit:{key}={val}"
    for key in ("no_code_change", "no_code_changes"):
        if dispatch_payload.get(key) is True:
            return f"explicit:{key}"
    for key in ("code_changes", "changes_code", "code_changed"):
        val = dispatch_payload.get(key)
        if val is False or str(val or "").strip().lower() in ("false", "no", "0"):
            return f"explicit:{key}=false"
    text = "\n".join(str(dispatch_payload.get(k) or "")
                     for k in _PROCEDURE_TEXT_FIELDS)
    if text and _NO_CODE_CHANGE_RE.search(text) and _PROCEDURE_OP_RE.search(text):
        return "text:no_code_change+procedure"
    return ""


def evaluate_coding_dispatch(repo_key: str, pr_number,
                             dispatch_payload: dict | None = None) -> dict:
    out = _evaluate_coding_dispatch_impl(repo_key, pr_number, dispatch_payload)
    _metrics_guard_inc(out.get("action") or "allow", out.get("reason") or "")
    return out


def _evaluate_coding_dispatch_impl(repo_key: str, pr_number,
                                   dispatch_payload: dict | None = None) -> dict:
    out = {"action": "allow", "verdict": "", "verdict_seq": 0,
           "verdict_head_sha": "", "live_head_sha": "", "existing_seq": 0,
           "fresh_context": "", "procedure_intent": "", "reason": "",
           "skipped": "", "verdict_issue_number": "", "verdict_created_at": "",
           "infra_cause": "", "infra_signal": "", "infra_duration": None,
           "infra_reason_code": "",
           "head_anchor_sha": "", "head_anchor_source": "",
           "compared_head_sha": "", "compared_live_head_sha": "",
           "adopted_tip_sha": "", "pushed_commit_sha": "",
           "previous_verdict_seq": 0, "previous_verdict_head_sha": "",
           "new_required_count": 0, "reanchor_field": "",
           "mustfix_unresolved": 0, "mustfix_summary": "", "verdict_round": 0,
           "verdict_base_sha": "", "live_base_sha": "",
           "mergeable": None, "conflict_passed": None, "baseline_evidence": ""}
    _pr = _normalize_pr(pr_number)
    _payload = dispatch_payload or {}
    _issue = _payload_issue_number(_payload)
    if not _pr:
        out["skipped"] = "no_pr"
        log.info(f"qa verdict guard: skipped=no_pr (repo={repo_key or '-'} "
                 f"issue=#{_issue or '-'} pr={str(pr_number or '') or '-'}); "
                 f"issue-level dispatch bypasses QA verdict alignment")
        return out
    if not repo_key:
        out["skipped"] = "no_repo"
        log.info(f"qa verdict guard: skipped=no_repo (issue=#{_issue or '-'} "
                 f"pr=#{_pr}); no repo to look up verdict")
        return out
    try:
        info = latest_qa_verdict(repo_key, _pr, issue_number=_issue)
        if not info:
            return out
        out.update(verdict=info.get("verdict") or "",
                   verdict_seq=int(info.get("seq") or 0),
                   verdict_head_sha=info.get("head_sha") or "",
                   verdict_base_sha=info.get("base_sha") or "",
                   verdict_issue_number=info.get("issue_number") or _issue,
                   verdict_created_at=info.get("created_at") or "",
                   mustfix_unresolved=int(info.get("mustfix_unresolved") or 0),
                   mustfix_summary=info.get("mustfix_summary") or "",
                   verdict_round=int(info.get("round") or 0),
                   infra_cause=info.get("infra_cause") or "",
                   infra_signal=info.get("infra_signal") or "",
                   infra_duration=info.get("infra_duration"),
                   infra_reason_code=info.get("infra_reason_code") or "")
        if not bool(info.get("conclusive", True)):
            out.update(action="block", reason=REASON_VERDICT_INCONCLUSIVE,
                       verdict="",
                       evidence_status=str(info.get("status") or ""),
                       evidence_basis=str(info.get("evidence_basis") or ""),
                       evidence_source=str(info.get("evidence_source") or ""))
            log.warning(
                f"qa verdict guard: no structured QA conclusion "
                f"(repo={repo_key} pr=#{_pr} seq={out['verdict_seq']} "
                f"status={out['evidence_status'] or '-'} "
                f"basis={out['evidence_basis'] or '-'}); "
                f"coding remediation not dispatched, retry qa or handle manually")
            return out
        verdict = out["verdict"]
        _has_mustfix = (verdict == QA_VERDICT_PASS_WITH_MUSTFIX
                        or (verdict == "pass" and out["mustfix_unresolved"] > 0))
        if verdict == QA_VERDICT_INFRA_ERROR:
            log.info(f"qa verdict guard: infra_error seq={out['verdict_seq']} "
                     f"issue=#{out['verdict_issue_number'] or '-'} "
                     f"verdict_at={out['verdict_created_at'] or '-'} "
                     f"reason_code={out['infra_reason_code'] or '-'} "
                     f"(repo={repo_key} pr=#{_pr}); block coding remediation, retry qa")
            out["action"] = "block"
            out["reason"] = REASON_INFRA_ERROR_RETRY
            return out
        if verdict == QA_VERDICT_POLICY_BLOCKED:
            log.info(f"qa verdict guard: policy_blocked seq={out['verdict_seq']} "
                     f"issue=#{out['verdict_issue_number'] or '-'} "
                     f"(repo={repo_key} pr=#{_pr}); not a review finding, "
                     f"block coding remediation")
            out["action"] = "block"
            out["reason"] = REASON_POLICY_BLOCKED
            return out
        if verdict not in ("pass", QA_VERDICT_PASS_WITH_MUSTFIX, "fail"):
            if verdict == "unknown":
                log.warning(f"qa verdict guard: verdict seq={out['verdict_seq']} "
                            f"unparseable (repo={repo_key} pr=#{_pr}); "
                            f"fail-open dispatch with original context")
                out["reason"] = "verdict_unknown_fail_open"
            return out
        if not out["verdict_head_sha"]:
            log.warning(f"qa verdict guard: verdict seq={out['verdict_seq']} has no "
                        f"head sha (repo={repo_key} pr=#{_pr}); fail-open dispatch")
            out["reason"] = "verdict_head_missing_fail_open"
            return out
        live_sha, live_reason = resolve_live_pr_head(repo_key, _pr)
        out["live_head_sha"] = live_sha
        if not live_sha:
            log.warning(f"qa verdict guard: live head unresolved "
                        f"(repo={repo_key} pr=#{_pr} reason={live_reason or '-'}); "
                        f"fail-open dispatch")
            out["reason"] = "live_head_unresolved_fail_open"
            return out
        _payload = dispatch_payload or {}
        anchor_sha, anchor_src = dispatch_head_anchor(_payload)
        transfer = diagnostic_transfer_shas(_payload)
        out.update(head_anchor_sha=anchor_sha, head_anchor_source=anchor_src,
                   adopted_tip_sha=transfer["adopted_tip_sha"],
                   pushed_commit_sha=transfer["pushed_commit_sha"],
                   reanchor_field=REANCHOR_FIELD)
        if anchor_sha:
            out.update(compared_head_sha=anchor_sha,
                       compared_live_head_sha=live_sha)
            if verdict == "pass" and not _has_mustfix:
                if _sha_aligned(anchor_sha, live_sha):
                    out["reason"] = REASON_HEAD_ANCHOR_ALIGNED
                    log.info(f"qa verdict guard: explicit head anchor aligned pr=#{_pr} "
                             f"anchor={anchor_sha[:12]} source={anchor_src} "
                             f"live_head={live_sha[:12]}; dispatch re-anchored")
                else:
                    out["reason"] = REASON_HEAD_ANCHOR_MISMATCH
                    log.warning(
                        f"qa verdict guard assertion: explicit head anchor mismatch pr=#{_pr} "
                        f"anchor={anchor_sha[:12]} source={anchor_src} "
                        f"live_head={live_sha[:12]} "
                        f"adopted_tip={out['adopted_tip_sha'][:12] or '-'} "
                        f"pushed_commit={out['pushed_commit_sha'][:12] or '-'}; "
                        f"transfer anchors are diagnostic only, fail-open dispatch")
                return out
        out.update(compared_head_sha=out["verdict_head_sha"],
                   compared_live_head_sha=live_sha)
        if not _sha_aligned(out["verdict_head_sha"], live_sha):
            log.info(f"qa verdict guard: head mismatch pr=#{_pr} "
                     f"verdict_head={out['verdict_head_sha'][:12]} "
                     f"live_head={live_sha[:12]}; keep original dispatch")
            out["reason"] = "head_mismatch"
            return out
        if _has_mustfix:
            from src.domains.runtime.event_store import (
                find_coding_dispatch_for_qa_verdict,
            )
            existing = find_coding_dispatch_for_qa_verdict(
                repo_key, _pr, out["verdict_seq"], out["verdict_head_sha"])
            if existing:
                out.update(action="dedupe",
                           existing_seq=int(existing.get("seq") or 0),
                           reason=REASON_VERDICT_MUSTFIX_DUPLICATE)
                return out
            out["fresh_context"] = build_fresh_coding_context(info, live_sha)
            out["reason"] = REASON_VERDICT_MUSTFIX_UNRESOLVED
            log.info(f"qa verdict guard: mustfix unresolved allowed pr=#{_pr} "
                     f"verdict_seq={out['verdict_seq']} "
                     f"round={out['verdict_round'] or '-'} "
                     f"mustfix={out['mustfix_unresolved']} "
                     f"head={out['verdict_head_sha'][:12]}")
            return out
        if verdict == "pass":
            procedure = detect_procedure_intent(dispatch_payload or {})
            if procedure:
                out["procedure_intent"] = procedure
                out["reason"] = REASON_PROCEDURE_DISPATCH
                log.info(f"qa verdict guard: procedure dispatch allowed pr=#{_pr} "
                         f"verdict_seq={out['verdict_seq']} intent={procedure}")
                return out
            _anchor = {"seq": out["verdict_seq"],
                       "head_sha": out["verdict_head_sha"],
                       "created_at": out["verdict_created_at"]}
            _newer = newer_conclusion_overriding_pass(
                repo_key, _pr, _anchor, live_sha)
            if _newer:
                from src.domains.runtime.event_store import (
                    find_coding_dispatch_for_qa_verdict,
                )

                _existing = find_coding_dispatch_for_qa_verdict(
                    repo_key, _pr, _newer["seq"], _newer.get("head_sha") or "")
                out.update(previous_verdict_seq=out["verdict_seq"],
                           previous_verdict_head_sha=out["verdict_head_sha"],
                           verdict=_newer.get("verdict") or "",
                           verdict_seq=int(_newer.get("seq") or 0),
                           verdict_head_sha=_newer.get("head_sha") or "",
                           verdict_created_at=_newer.get("created_at") or "",
                           verdict_issue_number=_newer.get("issue_number") or "",
                           new_required_count=int(_newer.get("required_count") or 0),
                           mustfix_unresolved=int(
                               _newer.get("mustfix_unresolved") or 0),
                           mustfix_summary=str(_newer.get("mustfix_summary") or ""),
                           compared_head_sha=_newer.get("head_sha") or "",
                           compared_live_head_sha=live_sha)
                if _existing:
                    out.update(action="dedupe",
                               existing_seq=int(_existing.get("seq") or 0),
                               reason=REASON_VERDICT_DUPLICATE)
                    log.info(
                        f"qa verdict guard: superseded verdict already dispatched "
                        f"pr=#{_pr} verdict_seq={out['verdict_seq']} "
                        f"existing_seq={out['existing_seq']}; dedupe")
                    return out
                out["fresh_context"] = build_superseded_coding_context(
                    _newer, _anchor, live_sha)
                out["reason"] = REASON_VERDICT_SUPERSEDED
                log.info(
                    f"qa verdict guard: new conclusion supersedes old pass "
                    f"pr=#{_pr} old_seq={_anchor['seq']} "
                    f"new_seq={out['verdict_seq']} "
                    f"verdict={out['verdict']} "
                    f"required={out['new_required_count']} "
                    f"head={out['verdict_head_sha'][:12]}; allow dispatch")
                return out
            # Issue #7686：head 未变但基线侧证据变化（base sha 前进 / mergeable
            # 或 conflict_passed 变为 false）→ 合法的冲突同步派发。证据不可得时
            # 保持原 head 对齐拦截（保守，不 fail-open）。
            _baseline = resolve_live_pr_baseline(repo_key, _pr)
            _b_head = str(_baseline.get("head_sha") or "").strip()
            _b_base = str(_baseline.get("base_sha") or "").strip()
            _b_mergeable = _baseline.get("mergeable")
            _b_conflict = _baseline.get("conflict_passed")
            if _b_head and not _sha_aligned(_b_head, live_sha):
                log.warning(f"qa verdict guard: baseline head mismatch pr=#{_pr} "
                            f"baseline_head={_b_head[:12]} live_head={live_sha[:12]}; "
                            f"ignore stale baseline evidence")
                _b_base, _b_mergeable, _b_conflict = "", None, None
            _evidence = baseline_change_evidence(
                out["verdict_base_sha"], _b_base, _b_mergeable, _b_conflict)
            out.update(live_base_sha=_b_base, mergeable=_b_mergeable,
                       conflict_passed=_b_conflict, baseline_evidence=_evidence)
            if _evidence:
                from src.domains.runtime.event_store import (
                    find_coding_dispatch_for_baseline_evidence,
                )

                _existing = find_coding_dispatch_for_baseline_evidence(
                    repo_key, _pr, live_sha, _b_base, _b_mergeable, _b_conflict)
                if _existing:
                    out.update(action="dedupe",
                               existing_seq=int(_existing.get("seq") or 0),
                               reason=REASON_BASELINE_EVIDENCE_DUPLICATE)
                    log.info(f"qa verdict guard: baseline evidence already "
                             f"dispatched pr=#{_pr} head={live_sha[:12]} "
                             f"base={_b_base[:12] or '-'} "
                             f"mergeable={_b_mergeable} conflict={_b_conflict} "
                             f"existing_seq={out['existing_seq']}; dedupe")
                    return out
                out["fresh_context"] = build_baseline_changed_context(
                    info, live_sha, _b_base, _evidence,
                    _b_mergeable, _b_conflict)
                out["reason"] = REASON_BASELINE_EVIDENCE_CHANGED
                log.info(f"qa verdict guard: baseline evidence changed "
                         f"pr=#{_pr} verdict_seq={out['verdict_seq']} "
                         f"head={live_sha[:12]} evidence={_evidence} "
                         f"base={_b_base[:12] or '-'} "
                         f"mergeable={_b_mergeable} conflict={_b_conflict}; "
                         f"allow conflict sync dispatch")
                return out
            if not (_b_base or _b_mergeable is not None
                    or _b_conflict is not None):
                log.warning(f"qa verdict guard: baseline evidence unavailable "
                            f"pr=#{_pr} ({_baseline.get('reason') or '-'}); "
                            f"keep head-aligned dedupe")
            out["action"] = "block"
            out["reason"] = REASON_VERDICT_ALIGNED
            log.warning(
                f"qa verdict guard assertion: aligned head still rejected pr=#{_pr} "
                f"verdict_seq={out['verdict_seq']} "
                f"verdict_head={out['verdict_head_sha'][:12]} "
                f"live_head={live_sha[:12]} anchor=- "
                f"adopted_tip={out['adopted_tip_sha'][:12] or '-'} "
                f"pushed_commit={out['pushed_commit_sha'][:12] or '-'}; "
                f"reanchor via payload.{REANCHOR_FIELD} if the worktree tip is the PR head")
            return out
        from src.domains.runtime.event_store import find_coding_dispatch_for_qa_verdict

        existing = find_coding_dispatch_for_qa_verdict(
            repo_key, _pr, out["verdict_seq"], out["verdict_head_sha"])
        if existing:
            out.update(action="dedupe", existing_seq=int(existing.get("seq") or 0),
                       reason=REASON_VERDICT_DUPLICATE)
            return out
        out["fresh_context"] = build_fresh_coding_context(info, live_sha)
        out["reason"] = "verdict_fail_dispatch"
        return out
    except Exception as e:
        log.warning(f"qa verdict guard: evaluate failed "
                    f"(repo={repo_key} pr=#{_pr}); fail-open dispatch: {e}")
        out["action"] = "allow"
        out["reason"] = "guard_error_fail_open"
        return out


def persist_review_head(repo_key: str, pr_number, payload: dict) -> dict:
    _payload = dict(payload) if isinstance(payload, dict) else {}
    for key in ("_review_head_sha", "review_head_sha"):
        if str(_payload.get(key) or "").strip():
            return _payload
    try:
        sha, reason = resolve_live_pr_head(repo_key, pr_number)
        if sha:
            _payload["_review_head_sha"] = sha
        else:
            log.warning(f"qa verdict guard: persist review head unresolved "
                        f"(repo={repo_key} pr=#{_normalize_pr(pr_number)} "
                        f"reason={reason or '-'})")
    except Exception as e:
        log.warning(f"qa verdict guard: persist review head failed: {e}")
    return _payload
