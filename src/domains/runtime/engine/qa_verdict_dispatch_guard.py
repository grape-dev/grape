from __future__ import annotations

import re

from src.api.pipeline_constants import (
    QA_INFRA_ERROR_RETRY_REASON,
    QA_VERDICT_INFRA_ERROR,
    QA_VERDICT_PASS_WITH_MUSTFIX,
    QA_VERDICT_POLICY_BLOCKED,
)
from src.kernel.config import log
from src.kernel.issue_ident import normalize_issue_ident
from src.kernel.pr_scope import normalize_pr_number
from src.kernel.sha_snapshot import MIN_SHA_LEN as _MIN_SHA_LEN

REASON_VERDICT_DUPLICATE = "qa_verdict_duplicate"
REASON_VERDICT_MUSTFIX_UNRESOLVED = "qa_verdict_mustfix_unresolved"
REASON_VERDICT_MUSTFIX_DUPLICATE = "qa_verdict_mustfix_duplicate"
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


def evaluate_coding_dispatch(repo_key: str, pr_number,
                             dispatch_payload: dict | None = None) -> dict:
    out = _evaluate_coding_dispatch_impl(repo_key, pr_number, dispatch_payload)
    _metrics_guard_inc(out.get("action") or "allow", out.get("reason") or "")
    return out


def _evaluate_coding_dispatch_impl(repo_key: str, pr_number,
                                   dispatch_payload: dict | None = None) -> dict:
    out = {"action": "allow", "verdict": "", "verdict_seq": 0,
           "verdict_head_sha": "", "live_head_sha": "", "existing_seq": 0,
           "fresh_context": "", "reason": "", "skipped": "",
           "verdict_issue_number": "", "verdict_created_at": "",
           "infra_cause": "", "infra_signal": "", "infra_duration": None,
           "infra_reason_code": "",
           "mustfix_unresolved": 0, "mustfix_summary": "", "verdict_round": 0}
    _pr = _normalize_pr(pr_number)
    _payload = dispatch_payload or {}
    _issue = _payload_issue_number(_payload)
    if not _pr:
        out["skipped"] = "no_pr"
        log.info(f"qa verdict guard: skipped=no_pr (repo={repo_key or '-'} "
                 f"issue=#{_issue or '-'} pr={str(pr_number or '') or '-'}); "
                 f"issue-level dispatch bypasses QA verdict checks")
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
            log.info(f"qa verdict guard: pass aligned dispatch allowed pr=#{_pr} "
                     f"verdict_seq={out['verdict_seq']} "
                     f"head={out['verdict_head_sha'][:12]}")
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
