from __future__ import annotations

import re
from datetime import datetime, timezone

from src.kernel.sha_snapshot import same_commit as _same_commit

CONTEXT_SHA_SOURCE = "a2a.context"
DELIVERY_SHA_SOURCE_API = "pulls.get:head.sha"
DELIVERY_SHA_SOURCE_UNRESOLVED = "unresolved"

# 权威口径（用户反馈原文）：本派发 context 若与 GRAPE_DELIVERY_SHA 不一致，
# context_sha 仅供参考、以 GRAPE_DELIVERY_SHA 为准。
AUTHORITY_NOTE = "context_sha 仅供参考、以 GRAPE_DELIVERY_SHA 为准"
ALIGNED_NOTE = "context 基准 sha 与 GRAPE_DELIVERY_SHA 指向同一提交"

# A13 观测接入（架构守护 S0a 整改 2026-11-30）：sha 权威对齐结果计数。
# 注册失败降级 None 不阻断派发路径；重导入经 registry 锚点复用同一实例
# （模式对齐 stale_uid.py _obs_counter，避免 DuplicateTimeseries 置 None）。
_A2A_SHA_AUTHORITY_ANCHOR = "_grape_runtime_a2a_sha_authority_total"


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
    except Exception as _anchor_e:  # noqa: BLE001
        pass
    return _counter


_a2a_sha_authority_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _a2a_sha_authority_total = _obs_counter(
        _A2A_SHA_AUTHORITY_ANCHOR,
        "grape_runtime_a2a_sha_authority_total",
        "a2a context/delivery sha authority outcomes by operation (issue #5108)",
        ["operation", "outcome"])
except Exception as _e:  # noqa: BLE001
    _a2a_sha_authority_total = None
    from src.kernel.config import log as _cfg_log
    _cfg_log.warning(f"a2a sha authority counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_sha_inc(operation: str, outcome: str) -> None:
    if _a2a_sha_authority_total is not None:
        try:
            _a2a_sha_authority_total.labels(operation=operation, outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            pass


# 至少含一个 a-f 的 7~64 位十六进制串（Issue #5440：SHA-1=40 / SHA-256=64）；
# 排除纯数字（issue/日期等）避免误判，边界断言防止命中更长 alnum 串的片段。
_SHA_RE = re.compile(r"(?<![0-9A-Za-z])(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}(?![0-9A-Za-z])")

# 「基准」语义提示词：优先取紧邻这些词的 sha，避免把正文里的其它提交号当基准。
_BASIS_HINTS = ("为基准", "基准", "base", "head", "sha", "commit", "提交")


def extract_reference_sha(context: str) -> str:
    text = str(context or "")
    if not text:
        return ""
    matches = list(_SHA_RE.finditer(text))
    if not matches:
        return ""
    lowered = text.lower()
    for match in matches:
        tail = lowered[match.end():match.end() + 12]
        if any(hint in tail for hint in _BASIS_HINTS):
            return match.group(0)
    return ""




def reconcile_context_sha(context: str, delivery_sha: str) -> dict:
    text = str(context or "")
    original = extract_reference_sha(text)
    target = (delivery_sha or "").strip()
    if not original:
        _metrics_sha_inc("reconcile", "no_reference")
        return {"context": text, "context_sha": "", "context_sha_original": ""}
    if target and _same_commit(original, target):
        _metrics_sha_inc("reconcile", "aligned")
        return {"context": text, "context_sha": original,
                "context_sha_original": ""}
    _metrics_sha_inc("reconcile", "preserved")
    return {"context": text, "context_sha": original,
            "context_sha_original": original}


def build_sha_authority_payload(context: str, pr_number, repo_key: str,
                                agent_name: str, *,
                                context_generated_at: str = "",
                                resolved_at: str = "",
                                resolver=None,
                                capture_base: bool = False) -> dict:
    text = str(context or "")
    pr = str(pr_number or "").strip()
    if not pr:
        return {}
    context_sha = extract_reference_sha(text)
    try:
        from src.domains.runtime.engine.repogit import is_inspector_agent
        inspector = bool(is_inspector_agent(agent_name))
    except Exception:  # noqa: BLE001 - 判定失败按非 inspector 处理，仅在带 sha 时解析
        inspector = False
    if not (inspector or context_sha or capture_base):
        return {}

    delivery_sha = ""
    delivery_ref = ""
    error = ""
    resolved = resolved_at or datetime.now(timezone.utc).isoformat()
    try:
        if resolver is None:
            from src.domains.runtime.engine.repogit import resolve_pr_head_from_api
            # B2（平台第2轮复审）：与门禁侧同一解析器同一重试口径
            # （qa_verdict_dispatch_guard._LIVE_HEAD_ATTEMPTS，#4842 有界重试）
            # ——避免「门禁3次放行而交付sha侧2次即降级」的分叉归因。
            # <undecided: 需要 PR head 解析抖动失败率实测定值>。
            try:
                from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                    _LIVE_HEAD_ATTEMPTS as _ATTEMPTS)
            except Exception:  # noqa: BLE001 - 取不到常量时回落同值
                _ATTEMPTS = 3
            resolved_info = resolve_pr_head_from_api(
                repo_key, pr, attempts=_ATTEMPTS, with_base=capture_base) or {}
        else:
            resolved_info = resolver(repo_key, pr) or {}
        delivery_sha = str(resolved_info.get("sha") or "").strip()
        delivery_ref = str(resolved_info.get("ref") or "").strip()
        base_sha = str(resolved_info.get("base_sha") or "").strip()
        base_ref = str(resolved_info.get("base_ref") or "").strip()
        if not delivery_sha:
            error = str(resolved_info.get("reason") or "no_head_sha")
    except Exception as exc:  # noqa: BLE001 - PR 查询失败降级为权威标注，不阻断派发
        error = f"pr_query_failed: {exc}"
        base_sha, base_ref = "", ""

    reconciled = reconcile_context_sha(text, delivery_sha)
    new_context = reconciled["context"]
    final_context_sha = reconciled["context_sha"]
    original_sha = reconciled["context_sha_original"]

    fields = {
        "context_sha": final_context_sha,
        "context_sha_source": CONTEXT_SHA_SOURCE,
        "context_sha_generated_at": str(context_generated_at or ""),
        "delivery_sha": delivery_sha,
        "delivery_sha_source": (DELIVERY_SHA_SOURCE_API if delivery_sha
                                else DELIVERY_SHA_SOURCE_UNRESOLVED),
        "delivery_sha_resolved_at": resolved,
        "sha_authority": ("delivery_sha" if delivery_sha
                          else ("context_sha" if final_context_sha else "")),
    }
    # Issue #5514：仅派发路径（capture_base=True）写目标 base 快照；默认 False
    # 严格保持存量返回结构不变（不额外产出 target_base_sha="" / source=unresolved）。
    if capture_base:
        from src.kernel.sha_snapshot import snapshot_fields
        fields.update(snapshot_fields(base_sha, base_ref, resolved_at=resolved))
    if delivery_ref:
        fields["delivery_ref"] = delivery_ref
    if original_sha:
        fields["context_sha_original"] = original_sha
    if delivery_sha:
        if final_context_sha and _same_commit(final_context_sha, delivery_sha):
            fields["sha_authority_note"] = ALIGNED_NOTE
        else:
            fields["sha_authority_note"] = AUTHORITY_NOTE
    else:
        fields["delivery_sha_error"] = error
        if final_context_sha:
            fields["sha_authority_note"] = AUTHORITY_NOTE
    return {"context": new_context, **fields}


def build_event_sha_echo(payload: dict) -> dict | None:
    if not isinstance(payload, dict):
        return None
    keys = ("context_sha", "delivery_sha", "sha_authority_note",
            "context_sha_original", "delivery_sha_error",
            "target_base_sha", "base_sha_mismatch")
    if not any(str(payload.get(k) or "").strip() for k in keys):
        return None
    delivery_sha = str(payload.get("delivery_sha") or "").strip()
    context_sha = str(payload.get("context_sha") or "").strip()
    return {
        "context_sha": context_sha,
        "context_sha_source": str(payload.get("context_sha_source") or ""),
        "context_sha_generated_at": str(payload.get("context_sha_generated_at") or ""),
        "context_sha_original": str(payload.get("context_sha_original") or ""),
        "delivery_sha": delivery_sha,
        "delivery_sha_source": str(payload.get("delivery_sha_source") or ""),
        "delivery_sha_resolved_at": str(payload.get("delivery_sha_resolved_at") or ""),
        "delivery_sha_error": str(payload.get("delivery_sha_error") or ""),
        "delivery_ref": str(payload.get("delivery_ref") or ""),
        "authoritative_sha": ("delivery_sha" if delivery_sha
                              else ("context_sha" if context_sha else "")),
        "authority_note": str(payload.get("sha_authority_note") or ""),
        # Issue #5514：目标 base sha 快照与失配标记。
        "target_base_sha": str(payload.get("target_base_sha") or ""),
        "target_base_ref": str(payload.get("target_base_ref") or ""),
        "target_base_sha_source": str(payload.get("target_base_sha_source") or ""),
        "target_base_sha_at": str(payload.get("target_base_sha_at") or ""),
        "target_base_sha_error": str(payload.get("target_base_sha_error") or ""),
        "base_sha_mismatch": bool(payload.get("base_sha_mismatch")),
        "base_sha_snapshot": str(payload.get("base_sha_snapshot") or ""),
        "base_sha_live": str(payload.get("base_sha_live") or ""),
        "base_sha_mismatch_reason": str(payload.get("base_sha_mismatch_reason") or ""),
        "base_sha_mismatch_at": str(payload.get("base_sha_mismatch_at") or ""),
        "base_sha_redispatched": bool(payload.get("base_sha_redispatched")),
    }
