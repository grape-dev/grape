"""Issue #5034：A2A 派发 coding 前「最新 QA verdict 与 PR head 对齐」去重门禁。

背景：PR #564 复审已在同一 head 通过（pipeline seq=138566）后，派发链仍按首轮
Required 清单再次交办 coding，造成无效复核与重复实现。

本模块提供两类纯函数能力，供 ``/api/a2a`` 派发入口在**建事件之前**调用：

1. ``latest_qa_verdict``：按 (repo, pr) 读最近一条 qa a2a 事件（seq 最大 = 评论/
   流水线顺序最新），结论复用 ``qa_gate.classify_qa_conclusion``（pass/fail/
   unknown），head sha 优先取派发时落库的 ``payload._review_head_sha``，缺失时
   从 context/result 的 commit/head 文本回溯（兼容 #5034 之前的存量事件）。
2. ``evaluate_coding_dispatch``：实时读取 PR 当前 head sha 并对齐判定。
   - pass + head 一致 → ``block``（不再派发 coding，由调用方写 event_skipped 留痕）；
   - fail + head 一致 → 首次放行并以最新一轮结论刷新 context；同 verdict 已派发
     过 → ``dedupe``（幂等键 (repo, pr, head_sha, verdict)，命中仅留痕）；
   - head 不一致 / 无 verdict / 结论不可解析 / 读取异常 → fail-open 放行并告警，
     守卫缺陷不得阻断正常调度。
"""
from __future__ import annotations

import re

from src.api.pipeline_constants import (
    QA_INFRA_ERROR_RETRY_REASON,
    QA_VERDICT_INFRA_ERROR,
)
from src.kernel.config import log
from src.kernel.sha_snapshot import MIN_SHA_LEN as _MIN_SHA_LEN

REASON_VERDICT_ALIGNED = "qa_verdict_head_aligned"
REASON_VERDICT_DUPLICATE = "qa_verdict_duplicate"
# Issue #5270：QA pass + head 一致，但本次派发是 rebase/squash 等不改代码的工序类
# 交办 → 放行（不进入代码修复去重阻断），并落可查询 reason 供审计。
REASON_PROCEDURE_DISPATCH = "qa_verdict_procedure_dispatch"

# Issue #5270：工序类意图判据。显式字段优先，其次 context/description 文本
# （必须同时出现「无代码改动」语义与 rebase/squash 等工序语义，避免把
# 「rebase 后修复冲突」这类真实代码修复误判为纯工序）。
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
_NO_CODE_CHANGE_RE = re.compile(
    r"(未[^。\n；;]{0,16}?代码[^。\n；;]{0,6}(?:改动|变更|修改|change)"
    r"|未[^。\n；;]{0,6}(?:改动|修改|变更)[^。\n；;]{0,8}?代码"
    r"|不[^。\n；;]{0,6}(?:改|修改|改动)[^。\n；;]{0,6}代码"
    r"|无[^。\n；;]{0,6}代码[^。\n；;]{0,6}(?:改动|变更|修改)"
    r"|no[ _-]?code[ _-]?changes?"
    r"|without[ _-]?(?:any[ _-]?)?code[ _-]?changes?"
    r"|docs?[ _-]?only)",
    re.IGNORECASE,
)
_PROCEDURE_OP_RE = re.compile(
    r"\b(?:rebase|squash|baseline[ _-]?sync|merge[ _-]?baseline|housekeeping)\b"
    r"|变基|压合|压栈|合并基线|基线同步|纯工序|工序类|流程类|门禁维护",
    re.IGNORECASE,
)
# Issue #6133：QA 会话被 infra 中断（SIGHUP/sandbox_evict/exit_code=-1）时归一为
# infra_error（可重试），不得按 verdict=fail 触发 coding 整改式重派。
# 两个常量单源定义于 src.api.pipeline_constants，本模块保留别名供既有调用方使用。
REASON_INFRA_ERROR_RETRY = QA_INFRA_ERROR_RETRY_REASON

# A13 观测接入（架构守护 S0a 整改 2026-11-30）：门禁判定结果计数。
# 注册失败降级 None 不阻断门禁路径；重导入经 registry 锚点复用同一实例
# （模式对齐 stale_uid.py _obs_counter，避免 DuplicateTimeseries 置 None）。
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
    except Exception as _anchor_e:  # noqa: BLE001 - 只读 registry 时不设锚点，退化为原行为
        log.debug(f"obs counter anchor unavailable: {type(_anchor_e).__name__}: {_anchor_e}")
    return _counter


_qa_verdict_guard_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _qa_verdict_guard_total = _obs_counter(
        _QA_VERDICT_GUARD_ANCHOR,
        "grape_runtime_qa_verdict_guard_total",
        "qa verdict dispatch guard decisions by action and reason (issue #5034)",
        ["action", "reason"])
except Exception as _e:  # noqa: BLE001
    _qa_verdict_guard_total = None
    log.warning(f"qa verdict guard counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_guard_inc(action: str, reason: str) -> None:
    """埋点失败不改变门禁判定（Metrics 不可用 = fail-open 观测）。"""
    if _qa_verdict_guard_total is not None:
        try:
            _qa_verdict_guard_total.labels(action=action, reason=reason or "noop").inc()
        except Exception:  # noqa: BLE001
            log.warning("qa verdict guard metric bump failed")


_SHA_TEXT_RE = re.compile(
    r"\b(?:commit|head(?:\s*sha)?|sha|被审\s*head)\s*[:=]?\s*([0-9a-f]{7,64})\b",
    re.IGNORECASE,
)
_HEAD_FIELDS = ("delivery_sha", "_review_head_sha", "review_head_sha",
                "head_sha", "_pr_sub_head_sha", "reviewed_head_sha",
                "_reviewed_head_sha")
# Issue #5034 R2：复用 #4842 的有界重试，避免一次抖动即 fail-open 放行重复派发。
_LIVE_HEAD_ATTEMPTS = 3


def _normalize_pr(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def _sha_aligned(a: str, b: str) -> bool:
    """head sha 对齐判定（Issue #5514 QA：统一委托 kernel.sha_snapshot.same_commit）。"""
    from src.kernel.sha_snapshot import same_commit
    return same_commit(a, b)


def _extract_sha_from_text(*texts) -> str:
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


def _event_head_sha(payload: dict, result: str = "", summary: str = "") -> str:
    """QA 事件记录的 head sha：payload 显式字段优先，其次 PR 对象，最后文本回溯。

    ``delivery_sha`` 是派发时经 ``pulls.get`` 解析的权威 head，排在最前；context
    已不再被改写成交付 sha，故其文本回溯只作存量事件兜底。
    """
    if isinstance(payload, dict):
        for key in _HEAD_FIELDS:
            val = str(payload.get(key) or "").strip().lower()
            if len(val) >= _MIN_SHA_LEN:
                return val
        pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
        if isinstance(pr_obj, dict):
            head = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
            val = str(head.get("sha") or pr_obj.get("sha") or "").strip().lower()
            if len(val) >= _MIN_SHA_LEN:
                return val
        ctx = str(payload.get("context") or "")
        sha = _extract_sha_from_text(ctx)
        if sha:
            return sha
    return _extract_sha_from_text(result, summary)


# Issue #5202：轮次维度与幂等键解析（QA 派发门禁 / 结论读路径共用）。
_QA_ROUND_KEY_RE = re.compile(r"qa[-_]?r(\d+)", re.IGNORECASE)
_ROUND_FIELDS = ("_qa_review_round", "round", "qa_round", "_qa_round",
                 "review_round", "_review_round", "round_number")


def normalize_round(value) -> int:
    """轮次归一为 >=0 的整数；缺省/非法返回 0（不误判同一轮次）。"""
    try:
        _v = int(str(value or "").strip())
    except (TypeError, ValueError):
        return 0
    return _v if _v > 0 else 0


def extract_round_from_text(*texts) -> int:
    """从幂等键/文本提取 ``qa-r<N>`` 轮次；未命中返回 0。"""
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
    """事件幂等键：payload 显式字段优先，其次调用方回退值。"""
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
    """QA 事件轮次：payload 显式 round 字段优先，其次幂等键的 ``qa-r<N>``。

    Issue #5202：上游 coding 交棒携带的 ``coding-pr<N>-fix-qa-r<N>`` 语义下沉为
    下游派发幂等判据；head_sha 文本提取失败时仍可凭轮次+幂等键命中。缺失返回 0。
    """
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
    """从 PR webhook 原始 payload 提取 ``(pr_number, head_sha)``。

    供 PR 订阅等非 ``/api/a2a`` 的 qa 事件创建点补全顶层 ``pr_number`` /
    ``_review_head_sha``（Issue #5034 R2）。缺失字段返回空串，调用方保留原值。
    """
    if not isinstance(payload, dict):
        return "", ""
    pr_obj = payload.get("pull_request") or payload.get("merge_request") or {}
    if not isinstance(pr_obj, dict):
        pr_obj = {}
    obj_attrs = payload.get("object_attributes") or {}
    if not isinstance(obj_attrs, dict):
        obj_attrs = {}
    # Issue #5468 复审：Note Hook 的 object_attributes.iid 是评论自身 id，PR 号在
    # noteable_iid；noteable_type=MergeRequest 时只能取 noteable_iid，不能回落 iid。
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
    """补齐 qa 事件 payload 的顶层 ``pr_number`` / ``_review_head_sha``（不覆盖已有值）。

    Issue #5468 复审：Note Hook（noteable_type=MergeRequest）的顶层 ``pr_number``
    可能已被历史 `ensure_pr_review_meta` 用评论 id（``object_attributes.iid``）污染；
    此时若能从 ``noteable_iid`` 得到真实 PR 号，必须覆盖该污染值，不能因「已有值」
    而保留。
    """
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


def latest_qa_verdict(repo_key: str, pr_number) -> dict:
    """最近一条 QA verdict（含对齐所需 head sha 与结论），无记录返回 {}。"""
    _pr = _normalize_pr(pr_number)
    if not (repo_key and _pr):
        return {}
    try:
        from src.domains.runtime.event_store import find_latest_qa_event_by_pr

        evt = find_latest_qa_event_by_pr(repo_key, _pr)
        if not evt:
            return {}
        from src.api.qa_gate import evaluate_qa_conclusion

        payload = evt.get("payload") or {}
        result = evt.get("result") or ""
        summary = evt.get("summary") or ""
        structured = evt.get("structured")
        # 一次检测同时拿到 verdict 与 infra 明细，避免 classify 后二次探测漂移。
        _eval = evaluate_qa_conclusion(
            evt.get("status") or "", result, structured,
            failure_info=evt.get("failure_info"),
            exit_code=evt.get("exit_code"), duration=evt.get("duration"))
        verdict = _eval.get("verdict") or "unknown"
        conclusion = ""
        if isinstance(structured, dict):
            conclusion = str(structured.get("conclusion") or "").strip()
        if not conclusion:
            conclusion = result.strip()
        _idem_key = event_idempotency_key(payload, evt.get("idempotency_key") or "")
        info = {
            "seq": int(evt.get("seq") or 0),
            "status": evt.get("status") or "",
            "verdict": verdict,
            "conclusion": conclusion,
            "head_sha": _event_head_sha(payload, result, summary),
            "pr_number": _pr,
            "round": event_round(payload, _idem_key, result, summary),
            "idempotency_key": _idem_key,
        }
        if verdict == QA_VERDICT_INFRA_ERROR:
            _infra = _eval.get("infra") or {}
            info.update(infra_cause=_infra.get("cause") or "",
                        infra_signal=_infra.get("signal") or "",
                        infra_duration=_infra.get("duration"),
                        infra_reason_code=_infra.get("reason_code") or "")
        return info
    except Exception as e:
        log.warning(f"qa verdict guard: latest verdict read failed "
                    f"({repo_key}/#{_pr}): {e}")
        return {}


def resolve_live_pr_head(repo_key: str, pr_number) -> tuple[str, str]:
    """实时读取 PR 当前 head sha（Issue #4842 读取链路复用），返回 (sha, reason)。"""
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
    """按最新一轮 verdict 组装 coding 派发 context（显式携带 verdict head sha）。

    verdict=fail 时以最新一轮 Required 清单为准，不拼回首轮调用方 context；
    其它结论（pass + head 漂移）在后面附调用方上下文，避免丢失派发原因。
    """
    info = verdict_info or {}
    conclusion = str(info.get("conclusion") or "").strip()
    if not conclusion:
        return ""
    verdict = str(info.get("verdict") or "").strip()
    head = str(info.get("head_sha") or "").strip()
    live = str(live_head or "").strip()
    parts = [f"PR #{info.get('pr_number') or ''} 最新一轮 QA verdict"
             f"（seq={info.get('seq') or 0}, verdict={verdict or 'unknown'}, "
             f"head_sha={head or live or '-'}）：{conclusion}"]
    if live and head and not _sha_aligned(head, live):
        parts.append(f"注意：PR 当前 head sha={live}，与上述 verdict 依据的 head 不一致。")
    _orig = str(original_context or "").strip()
    if verdict != "fail" and _orig and _orig not in conclusion:
        parts.append(f"调用方上下文：{_orig}")
    return "\n".join(parts)


def detect_procedure_intent(dispatch_payload: dict) -> str:
    """Issue #5270：识别「仅 rebase/squash 等不改代码工序」的交办意图。

    返回非空字符串 = 命中工序意图（值说明命中来源，便于审计）；空串 = 未命中。
    显式 ``payload.task_kind=procedure`` 等字段优先；文本判据必须**同时**出现
    「无代码改动」语义与 rebase/squash 等工序语义，避免把「rebase 后修复冲突」
    误判成纯工序而放行真实代码修复。
    """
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
    """coding 派发前门禁判定（A13：出结果后单点埋点，不改判定逻辑）。

    返回 ``{action, verdict, verdict_seq, verdict_head_sha, live_head_sha,
    existing_seq, fresh_context, procedure_intent, reason}``；``action`` ∈
    allow/block/dedupe。``dispatch_payload`` 用于 Issue #5270 识别工序类意图
    （缺省不传时维持原行为）。任何读取/解析异常均 fail-open（action=allow）并告警。
    """
    out = _evaluate_coding_dispatch_impl(repo_key, pr_number, dispatch_payload)
    _metrics_guard_inc(out.get("action") or "allow", out.get("reason") or "")
    return out


def _evaluate_coding_dispatch_impl(repo_key: str, pr_number,
                                   dispatch_payload: dict | None = None) -> dict:
    out = {"action": "allow", "verdict": "", "verdict_seq": 0,
           "verdict_head_sha": "", "live_head_sha": "", "existing_seq": 0,
           "fresh_context": "", "procedure_intent": "", "reason": "",
           "infra_cause": "", "infra_signal": "", "infra_duration": None,
           "infra_reason_code": ""}
    _pr = _normalize_pr(pr_number)
    if not (repo_key and _pr):
        return out
    try:
        info = latest_qa_verdict(repo_key, _pr)
        if not info:
            return out
        out.update(verdict=info.get("verdict") or "",
                   verdict_seq=int(info.get("seq") or 0),
                   verdict_head_sha=info.get("head_sha") or "",
                   infra_cause=info.get("infra_cause") or "",
                   infra_signal=info.get("infra_signal") or "",
                   infra_duration=info.get("infra_duration"),
                   infra_reason_code=info.get("infra_reason_code") or "")
        verdict = out["verdict"]
        if verdict == QA_VERDICT_INFRA_ERROR:
            # Issue #6133：infra 中断不是审查结论，不触发 coding 整改式重派；
            # 明确区分后交回重试 QA（可重试，非 fail）。
            log.info(f"qa verdict guard: infra_error seq={out['verdict_seq']} "
                     f"reason_code={out['infra_reason_code'] or '-'} "
                     f"(repo={repo_key} pr=#{_pr}); block coding remediation, retry qa")
            out["action"] = "block"
            out["reason"] = REASON_INFRA_ERROR_RETRY
            return out
        if verdict not in ("pass", "fail"):
            # 无结论/不可解析 = fail-open，保持原派发行为。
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
        if verdict == "pass":
            # Issue #5270：pass + head 一致时先识别工序类意图；rebase/squash 等
            # 不改代码的交办放行（保留 head 一致前提），其余仍按「已审完」阻断。
            procedure = detect_procedure_intent(dispatch_payload or {})
            if procedure:
                out["procedure_intent"] = procedure
                out["reason"] = REASON_PROCEDURE_DISPATCH
                log.info(f"qa verdict guard: procedure dispatch allowed pr=#{_pr} "
                         f"verdict_seq={out['verdict_seq']} intent={procedure}")
                return out
            out["action"] = "block"
            out["reason"] = REASON_VERDICT_ALIGNED
            return out
        # verdict=fail 且 head 一致：同一轮 verdict 只派发一次。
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
    """qa 派发事件落库前记录被审 head sha（供后续 coding 门禁对齐）。

    调用方已带 ``_review_head_sha`` 时不重复外呼；解析失败只告警，不阻断派发
    （门禁侧按 head 缺失 fail-open 处理）。
    """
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
