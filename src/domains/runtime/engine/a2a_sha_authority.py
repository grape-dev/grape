from __future__ import annotations

import re
from datetime import datetime, timezone

from src.kernel.sha_snapshot import (
    ERROR_NO_BASE_SHA, ERROR_TARGET_BRANCH_UNRESOLVED, ERROR_VCS,
    SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD, SNAPSHOT_NOT_APPLICABLE_FIELD,
    SNAPSHOT_PR_FIELD, SNAPSHOT_REF_FIELD, SNAPSHOT_SOURCE_FIELD,
    SOURCE_API, SOURCE_BRANCH_TIP, SOURCE_EXISTING_SNAPSHOT, SOURCE_OPEN_PR,
    SOURCE_UNRESOLVED, classify_base_sha_error, not_applicable_snapshot_fields,
    resolved_snapshot_fields,
    same_commit as _same_commit, snapshot_fields,
)

CONTEXT_SHA_SOURCE = "a2a.context"
DELIVERY_SHA_SOURCE_API = "pulls.get:head.sha"
DELIVERY_SHA_SOURCE_UNRESOLVED = "unresolved"
# 交付 head 来自 PR 审查锚点二次校验按实时分支 tip 刷新的值（Issue #7255）：provider
# 的 `pulls get` 详情可能滞后于分支真实 tip（#5204），此时刷新锚点比 provider 快照新。
DELIVERY_SHA_SOURCE_ANCHOR = "pr_review.anchor:revalidated"


def normalize_pr_ref(pr_number) -> str:
    """把派发载荷里的 PR 引用归一成「真实 PR 号」或空串。

    无现存 PR 的建 PR 类卡片会带 ``pr_number=0``（JSON 数字或字符串）。``0``
    不是真实 PR：按 PR 号查询只会得到 ``invalid_pr_number`` 并跳过分支 tip 解析。
    因此 ``0`` / ``#0`` / 空 一律归一为空串，只有正整数原样返回；非法非数字
    保持原值交由下游显式拒绝。
    """
    raw = str(pr_number if pr_number is not None else "").strip().lstrip("#")
    if not raw:
        return ""
    try:
        if int(raw) == 0:
            return ""
    except (TypeError, ValueError):
        return raw
    return raw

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


def _with_source_pr(fields: dict, pr_number: str, source: str) -> dict:
    """仅当 base 取自 PR ``base.sha`` 时附带来源 PR 号（Issue #7191）。

    分支 tip / 既有快照的 sha 与 PR ``base.sha``（PR 创建时冻结）可能不同，
    带上 PR 号会让下游反查到不一致基线，故这些来源不写。
    """
    pr = normalize_pr_ref(pr_number)
    if (pr and str(fields.get(SNAPSHOT_FIELD) or "").strip()
            and str(source or "").strip() in (SOURCE_API, SOURCE_OPEN_PR)):
        fields[SNAPSHOT_PR_FIELD] = pr
    return fields


def resolve_target_base_sha(repo_key: str, *, pr_base_sha: str = "",
                            pr_base_ref: str = "", target_branch: str = "",
                            existing_base_sha: str = "",
                            existing_base_ref: str = "",
                            resolved_at: str = "",
                            issue_number="",
                            associated_pr_number="",
                            associated_pr_error="",
                            branch_resolver=None,
                            open_pr_resolver=None,
                            default_branch_resolver=None,
                            not_applicable: bool = False) -> dict:
    """按确定性优先级解析目标 base sha（Issue #6609 / #6874 / #7191）。

    优先级：PR ``base.sha`` → 同 Issue open PR 的 ``base.sha`` → open PR ``base.ref`` /
    PR ``base.ref`` / 目标分支的 tip → 已有快照。命中返回 ``resolved_snapshot_fields``
    （已清除 unresolved/error），并在来源 PR 可知时附带 ``target_base_sha_pr``；
    全部失败把低层错误归并为 ``no_associated_pr`` / ``pr_base_missing`` / ``vcs_error``，
    **不回落到仓库默认分支**；失败态若 ``target_base_ref`` 为空，用默认分支作候选提示
    （sha 仍为空、unresolved 保持真）。

    ``not_applicable=True`` 时（非代码/文档类卡片，Issue #7177）直接返回显式
    not_applicable 字段并短路整条解析链；不进入 open PR / 分支 tip 查询。

    ``associated_pr_number`` 为调用方已知的关联 PR（显式派发 PR 或 open PR 预检结果），
    ``associated_pr_error`` 为查询该 PR 时的低层错误（由本函数统一归类，调用方不再各自
    判定 VCS 语义）；``branch_resolver(repo_key, branch) -> {sha, ref, source, error}`` 可注入，
    默认 ``repogit.resolve_branch_tip_sha``；``open_pr_resolver(repo_key, issue_number)
    -> {base_sha, base_ref, ...}`` 默认不启用，由派发/只读入口显式传入。
    """
    stamp = str(resolved_at or "").strip() or datetime.now(timezone.utc).isoformat()
    ref = str(target_branch or pr_base_ref or "").strip()
    if not_applicable:
        return not_applicable_snapshot_fields(ref, resolved_at=stamp)
    pr_sha = str(pr_base_sha or "").strip()
    source_pr = normalize_pr_ref(associated_pr_number)
    has_associated_pr = bool(source_pr or pr_sha or str(pr_base_ref or "").strip())
    if pr_sha:
        return _with_source_pr(resolved_snapshot_fields(
            pr_sha, str(pr_base_ref or ref).strip(), SOURCE_API, stamp),
            source_pr, SOURCE_API)
    # Issue #6874：同 Issue 的在途 open PR 是建 PR 卡最确定的 base 来源，其 base.ref
    # 优先于场景 work branch；同 Issue open PR 预检缺失且场景未配 work branch 时落
    # unresolved。
    open_pr_error = ""
    if open_pr_resolver is not None and str(issue_number or "").strip():
        try:
            _open_pr = open_pr_resolver(repo_key, issue_number) or {}
        except Exception as exc:  # noqa: BLE001 - 预检失败继续走分支 tip
            _open_pr = {"error": f"open_pr_precheck_failed: {exc}"}
        open_pr_error = str(_open_pr.get("error") or "").strip()
        _open_pr_no = normalize_pr_ref(_open_pr.get("pr_number"))
        _open_ref = str(_open_pr.get("base_ref") or "").strip()
        _open_sha = str(_open_pr.get("base_sha") or "").strip()
        if _open_pr_no or _open_sha or _open_ref:
            has_associated_pr = True
            source_pr = source_pr or _open_pr_no
        if _open_sha:
            # sha 取自该 open PR 的 base.sha；来源 PR 必须是它本身，而不是调用方传入的
            # 显式 PR（后者缺 base 才走到这里，标成它会指向不一致的基线）。
            return _with_source_pr(resolved_snapshot_fields(
                _open_sha, str(_open_ref or ref).strip(),
                SOURCE_OPEN_PR, stamp), _open_pr_no or source_pr, SOURCE_OPEN_PR)
        if _open_ref:
            ref = _open_ref
    branch_error = ""
    if ref:
        _resolver = branch_resolver
        if _resolver is None:
            try:
                from src.domains.runtime.engine.repogit import (
                    resolve_branch_tip_sha as _resolver,
                )
            except Exception:  # noqa: BLE001 - 导入失败按不可达显式返回
                _resolver = None
                branch_error = "vcs_unreachable"
        if _resolver is not None:
            try:
                tip = _resolver(repo_key, ref) or {}
            except Exception as exc:  # noqa: BLE001 - 解析异常不抛给派发链
                tip = {"sha": "", "error": "vcs_unreachable", "detail": str(exc)}
            if str(tip.get("sha") or "").strip():
                _tip_source = str(tip.get("source") or SOURCE_BRANCH_TIP)
                return _with_source_pr(resolved_snapshot_fields(
                    tip["sha"], str(tip.get("ref") or ref).strip(),
                    _tip_source, stamp), source_pr, _tip_source)
            branch_error = str(tip.get("error") or "target_branch_not_found")
    else:
        branch_error = ERROR_TARGET_BRANCH_UNRESOLVED
    existing = str(existing_base_sha or "").strip()
    if existing:
        return _with_source_pr(resolved_snapshot_fields(
            existing, str(existing_base_ref or ref).strip(),
            SOURCE_EXISTING_SNAPSHOT, stamp), source_pr, SOURCE_EXISTING_SNAPSHOT)
    out = snapshot_fields("", ref, source=SOURCE_UNRESOLVED, resolved_at=stamp)
    if not str(out.get(SNAPSHOT_REF_FIELD) or "").strip() \
            and default_branch_resolver is not None:
        try:
            _candidate = str(default_branch_resolver(repo_key) or "").strip()
        except Exception:  # noqa: BLE001 - 候选分支取不到时保持空串
            _candidate = ""
        if _candidate:
            out[SNAPSHOT_REF_FIELD] = _candidate
    # 关联 PR 查询失败 / 同 Issue open PR 预检失败都是 VCS 异常：分支 tip 同样不可得
    # 时不能落 no_associated_pr（下游会误判「无关联 PR」），必须归到 vcs_error。
    failure_error = branch_error or ERROR_NO_BASE_SHA
    for _query_error in (associated_pr_error, open_pr_error):
        if _query_error and classify_base_sha_error(
                _query_error, has_associated_pr=has_associated_pr) == ERROR_VCS:
            failure_error = _query_error
            break
    out[SNAPSHOT_ERROR_FIELD] = classify_base_sha_error(
        failure_error, has_associated_pr=has_associated_pr)
    return out


def build_sha_authority_payload(context: str, pr_number, repo_key: str,
                                agent_name: str, *,
                                context_generated_at: str = "",
                                resolved_at: str = "",
                                resolver=None,
                                capture_base: bool = False,
                                target_branch: str = "",
                                existing_base_sha: str = "",
                                existing_base_ref: str = "",
                                issue_number="",
                                branch_resolver=None,
                                open_pr_resolver=None,
                                default_branch_resolver=None,
                                delivery_anchor_sha: str = "",
                                not_applicable: bool = False) -> dict:
    text = str(context or "")
    pr = normalize_pr_ref(pr_number)
    if capture_base and not_applicable:
        # Issue #7177：非代码/文档类卡片显式标 not_applicable 并短路解析链。
        return {"context": text, **not_applicable_snapshot_fields(
            str(target_branch or "").strip(), resolved_at=resolved_at)}
    if not pr:
        # Issue #6609：建 PR 类派发卡片（pr_number=0）不再短路；按目标分支 tip /
        # 已有快照解析 base，失败显式标错误码供 Agent 侧闭环。
        # Issue #6874：先预检同 Issue 的 open PR，再按分支 tip / 既有快照解析。
        if not capture_base:
            return {}
        resolved = resolve_target_base_sha(
            repo_key, target_branch=target_branch,
            existing_base_sha=existing_base_sha,
            existing_base_ref=existing_base_ref,
            resolved_at=resolved_at, issue_number=issue_number,
            branch_resolver=branch_resolver,
            open_pr_resolver=open_pr_resolver,
            default_branch_resolver=default_branch_resolver)
        out = {"context": text, **resolved}
        # 分支 tip / 既有快照命中不写来源 PR；显式空串覆盖上一派残留的 PR 号。
        if out.get(SNAPSHOT_FIELD) and SNAPSHOT_PR_FIELD not in out:
            out[SNAPSHOT_PR_FIELD] = ""
        return out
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

    # Issue #7255：revalidate 已按实时分支 tip 刷新锚点时，该锚点比可能滞后的
    # provider 详情更新（#5204），作为交付 head 权威来源覆盖之。只覆盖 sha，ref 仍
    # 沿用 provider（分支 ref 不随单次 push 变化）。
    anchor_sha = str(delivery_anchor_sha or "").strip()
    if anchor_sha:
        delivery_sha = anchor_sha
        error = ""

    base_source = SOURCE_API
    base_error = ""
    base_ref_out = base_ref
    base_pr = pr
    if capture_base and not base_sha:
        # Issue #6609/#6874：PR base.sha 缺失时统一走解析链（目标分支 / PR base.ref /
        # 同 Issue open PR / 既有快照），解析链自取 base，调用方无需注入 branch_resolver。
        # 默认 resolver 不可用时，PR 只给 base.ref 会落 unresolved。
        _fallback_branch = str(target_branch or base_ref or "").strip()
        _resolved = resolve_target_base_sha(
            repo_key, target_branch=_fallback_branch, resolved_at=resolved,
            existing_base_sha=existing_base_sha,
            existing_base_ref=existing_base_ref,
            issue_number=issue_number, associated_pr_number=pr,
            associated_pr_error=error,
            branch_resolver=branch_resolver,
            open_pr_resolver=open_pr_resolver,
            default_branch_resolver=default_branch_resolver)
        _resolved_sha = str(_resolved.get(SNAPSHOT_FIELD) or "").strip()
        if _resolved_sha:
            base_sha = _resolved_sha
            base_ref = str(_resolved.get(SNAPSHOT_REF_FIELD) or _fallback_branch)
            base_source = str(_resolved.get(SNAPSHOT_SOURCE_FIELD)
                              or SOURCE_BRANCH_TIP)
            # 落库的 PR 号只来自解析结果：借用 open PR base.sha 时是 open PR，
            # 分支 tip / 既有快照则为空，不能回退成显式 PR 号。
            base_pr = str(_resolved.get(SNAPSHOT_PR_FIELD) or "")
        else:
            base_error = str(_resolved.get(SNAPSHOT_ERROR_FIELD)
                             or ERROR_NO_BASE_SHA)
            base_ref_out = str(_resolved.get(SNAPSHOT_REF_FIELD) or base_ref)

    reconciled = reconcile_context_sha(text, delivery_sha)
    new_context = reconciled["context"]
    final_context_sha = reconciled["context_sha"]
    original_sha = reconciled["context_sha_original"]

    fields = {
        "context_sha": final_context_sha,
        "context_sha_source": CONTEXT_SHA_SOURCE,
        "context_sha_generated_at": str(context_generated_at or ""),
        "delivery_sha": delivery_sha,
        "delivery_sha_source": ((DELIVERY_SHA_SOURCE_ANCHOR if anchor_sha
                                 else DELIVERY_SHA_SOURCE_API)
                                if delivery_sha
                                else DELIVERY_SHA_SOURCE_UNRESOLVED),
        "delivery_sha_resolved_at": resolved,
        "sha_authority": ("delivery_sha" if delivery_sha
                          else ("context_sha" if final_context_sha else "")),
    }
    # Issue #5514：仅派发路径（capture_base=True）写目标 base 快照；默认 False
    # 严格保持存量返回结构不变（不额外产出 target_base_sha="" / source=unresolved）。
    if capture_base:
        if base_sha:
            fields.update(resolved_snapshot_fields(
                base_sha, base_ref, base_source, resolved_at=resolved))
            # 来源 PR 只随 PR base.sha 写入（_with_source_pr 单一判定）；其余来源显式
            # 写空串，覆盖上一派残留的 PR 号，否则 merge 只更新已有键会保留旧值。
            _with_source_pr(fields, base_pr, base_source)
            if SNAPSHOT_PR_FIELD not in fields:
                fields[SNAPSHOT_PR_FIELD] = ""
        else:
            fields.update(snapshot_fields(base_sha, base_ref_out,
                                          resolved_at=resolved))
            fields[SNAPSHOT_ERROR_FIELD] = base_error or ERROR_NO_BASE_SHA
    if delivery_ref:
        fields["delivery_ref"] = delivery_ref
        # Issue #6873：显式携带 PR head ref，供下游工具核对本地分支与目标一致性。
        fields["pr_head_ref"] = delivery_ref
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
            "context_sha_original", "delivery_sha_error", "pr_head_ref",
            "target_base_sha", "target_base_sha_error",
            "target_base_sha_unresolved", "target_base_sha_not_applicable",
            "base_sha_mismatch",
            "reviewed_head_sha")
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
        "pr_head_ref": str(payload.get("pr_head_ref")
                           or payload.get("delivery_ref") or ""),
        "authoritative_sha": ("delivery_sha" if delivery_sha
                              else ("context_sha" if context_sha else "")),
        "authority_note": str(payload.get("sha_authority_note") or ""),
        # Issue #6675：完成时回写的实际被审 head（含漂移切换后的最终 head）。
        "reviewed_head_sha": str(payload.get("reviewed_head_sha")
                                 or payload.get("_reviewed_head_sha") or ""),
        # Issue #5514：目标 base sha 快照与失配标记。
        "target_base_sha": str(payload.get("target_base_sha") or ""),
        "target_base_ref": str(payload.get("target_base_ref") or ""),
        "target_base_sha_source": str(payload.get("target_base_sha_source") or ""),
        "target_base_sha_pr": str(payload.get("target_base_sha_pr") or ""),
        "target_base_sha_at": str(payload.get("target_base_sha_at") or ""),
        "target_base_sha_error": str(payload.get("target_base_sha_error") or ""),
        "target_base_sha_unresolved": bool(payload.get("target_base_sha_unresolved")),
        "target_base_sha_not_applicable": bool(
            payload.get("target_base_sha_not_applicable")),
        "base_sha_mismatch": bool(payload.get("base_sha_mismatch")),
        "base_sha_snapshot": str(payload.get("base_sha_snapshot") or ""),
        "base_sha_live": str(payload.get("base_sha_live") or ""),
        "base_sha_mismatch_reason": str(payload.get("base_sha_mismatch_reason") or ""),
        "base_sha_mismatch_at": str(payload.get("base_sha_mismatch_at") or ""),
        "base_sha_redispatched": bool(payload.get("base_sha_redispatched")),
        # Issue #7017：基线三元一致性解析标注（冲突 / 未声明 / sha 不可解析）。
        "baseline_reason": str(payload.get("baseline_reason") or ""),
        "baseline_source": str(payload.get("baseline_source") or ""),
        "baseline_conflict": bool(payload.get("baseline_conflict")),
        "baseline_values": payload.get("baseline_values") or {},
        "baseline_priority": str(payload.get("baseline_priority") or ""),
    }
