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

from src.kernel.config import log

REASON_VERDICT_ALIGNED = "qa_verdict_head_aligned"
REASON_VERDICT_DUPLICATE = "qa_verdict_duplicate"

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
    r"\b(?:commit|head(?:\s*sha)?|sha|被审\s*head)\s*[:=]?\s*([0-9a-f]{7,40})\b",
    re.IGNORECASE,
)
_HEAD_FIELDS = ("_review_head_sha", "review_head_sha", "head_sha",
                "_pr_sub_head_sha", "reviewed_head_sha", "_reviewed_head_sha")
_MIN_SHA_LEN = 7
# Issue #5034 R2：复用 #4842 的有界重试，避免一次抖动即 fail-open 放行重复派发。
_LIVE_HEAD_ATTEMPTS = 3


def _normalize_pr(pr_number) -> str:
    return str(pr_number or "").strip().lstrip("#")


def _sha_aligned(a: str, b: str) -> bool:
    """head sha 对齐判定：允许 7-40 位短 sha，二者其一为另一前缀即一致。"""
    _a = str(a or "").strip().lower()
    _b = str(b or "").strip().lower()
    if len(_a) < _MIN_SHA_LEN or len(_b) < _MIN_SHA_LEN:
        return False
    return _a.startswith(_b) or _b.startswith(_a)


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
    """QA 事件记录的 head sha：payload 显式字段优先，其次 PR 对象，最后文本回溯。"""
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
    pr_number = str(pr_obj.get("number") or pr_obj.get("iid") or "").strip().lstrip("#")
    if not pr_number:
        pr_number = str(obj_attrs.get("iid") or obj_attrs.get("number") or "").strip().lstrip("#")
    head_obj = pr_obj.get("head") if isinstance(pr_obj.get("head"), dict) else {}
    head_sha = str(head_obj.get("sha") or pr_obj.get("sha") or "").strip().lower()
    if not head_sha and isinstance(obj_attrs.get("last_commit"), dict):
        head_sha = str(obj_attrs["last_commit"].get("id") or "").strip().lower()
    return pr_number, head_sha


def ensure_pr_review_meta(payload: dict) -> dict:
    """补齐 qa 事件 payload 的顶层 ``pr_number`` / ``_review_head_sha``（不覆盖已有值）。"""
    out = dict(payload) if isinstance(payload, dict) else {}
    pr_number, head_sha = pr_review_meta_from_payload(out)
    if pr_number and not str(out.get("pr_number") or "").strip():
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
        from src.api.qa_gate import classify_qa_conclusion

        payload = evt.get("payload") or {}
        result = evt.get("result") or ""
        summary = evt.get("summary") or ""
        verdict = classify_qa_conclusion(
            evt.get("status") or "", result, evt.get("structured"))
        conclusion = ""
        structured = evt.get("structured")
        if isinstance(structured, dict):
            conclusion = str(structured.get("conclusion") or "").strip()
        if not conclusion:
            conclusion = result.strip()
        return {
            "seq": int(evt.get("seq") or 0),
            "status": evt.get("status") or "",
            "verdict": verdict,
            "conclusion": conclusion,
            "head_sha": _event_head_sha(payload, result, summary),
            "pr_number": _pr,
        }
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


def evaluate_coding_dispatch(repo_key: str, pr_number) -> dict:
    """coding 派发前门禁判定（A13：出结果后单点埋点，不改判定逻辑）。

    返回 ``{action, verdict, verdict_seq, verdict_head_sha, live_head_sha,
    existing_seq, fresh_context, reason}``；``action`` ∈ allow/block/dedupe。
    任何读取/解析异常均 fail-open（action=allow）并告警。
    """
    out = _evaluate_coding_dispatch_impl(repo_key, pr_number)
    _metrics_guard_inc(out.get("action") or "allow", out.get("reason") or "")
    return out


def _evaluate_coding_dispatch_impl(repo_key: str, pr_number) -> dict:
    out = {"action": "allow", "verdict": "", "verdict_seq": 0,
           "verdict_head_sha": "", "live_head_sha": "", "existing_seq": 0,
           "fresh_context": "", "reason": ""}
    _pr = _normalize_pr(pr_number)
    if not (repo_key and _pr):
        return out
    try:
        info = latest_qa_verdict(repo_key, _pr)
        if not info:
            return out
        out.update(verdict=info.get("verdict") or "",
                   verdict_seq=int(info.get("seq") or 0),
                   verdict_head_sha=info.get("head_sha") or "")
        verdict = out["verdict"]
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
