from __future__ import annotations

import re
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.sha_snapshot import (
    EMPTY_REPO_FIELD, ERROR_EMPTY_REPO, ERROR_NO_BASE_SHA,
    ERROR_TARGET_BRANCH_NOT_FOUND, ERROR_TARGET_BRANCH_UNRESOLVED, ERROR_VCS,
    SNAPSHOT_ERROR_FIELD, SNAPSHOT_FIELD, SNAPSHOT_NOT_APPLICABLE_FIELD,
    SNAPSHOT_PR_FIELD, SNAPSHOT_REF_FIELD, SNAPSHOT_SOURCE_FIELD,
    SOURCE_API, SOURCE_BRANCH_TIP, SOURCE_EXISTING_SNAPSHOT, SOURCE_OPEN_PR,
    SOURCE_UNRESOLVED, classify_base_sha_error, empty_repo_snapshot_fields,
    not_applicable_snapshot_fields, resolved_snapshot_fields,
    same_commit as _same_commit, snapshot_fields,
)

CONTEXT_SHA_SOURCE = "a2a.context"
DELIVERY_SHA_SOURCE_API = "pulls.get:head.sha"
DELIVERY_SHA_SOURCE_UNRESOLVED = "unresolved"
DELIVERY_SHA_SOURCE_ANCHOR = "pr_review.anchor:revalidated"


def normalize_pr_ref(pr_number) -> str:
    raw = str(pr_number if pr_number is not None else "").strip().lstrip("#")
    if not raw:
        return ""
    try:
        if int(raw) == 0:
            return ""
    except (TypeError, ValueError):
        return raw
    return raw

AUTHORITY_NOTE = "context_sha 仅供参考、以 GRAPE_DELIVERY_SHA 为准"
ALIGNED_NOTE = "context 基准 sha 与 GRAPE_DELIVERY_SHA 指向同一提交"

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
    except Exception as _anchor_e:
        pass
    return _counter


_a2a_sha_authority_total = None
try:
    _a2a_sha_authority_total = _obs_counter(
        _A2A_SHA_AUTHORITY_ANCHOR,
        "grape_runtime_a2a_sha_authority_total",
        "a2a context/delivery sha authority outcomes by operation (issue #5108)",
        ["operation", "outcome"])
except Exception as _e:
    _a2a_sha_authority_total = None
    from src.kernel.config import log as _cfg_log
    _cfg_log.warning(f"a2a sha authority counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_sha_inc(operation: str, outcome: str) -> None:
    if _a2a_sha_authority_total is not None:
        try:
            _a2a_sha_authority_total.labels(operation=operation, outcome=outcome).inc()
        except Exception:
            pass


_SHA_RE = re.compile(r"(?<![0-9A-Za-z])(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}(?![0-9A-Za-z])")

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
                            empty_repo_probe=None,
                            not_applicable: bool = False) -> dict:
    """按确定性优先级解析目标 base sha（Issue #6609 / #6874 / #7191）。

    优先级：PR ``base.sha`` → 同 Issue open PR 的 ``base.sha`` → open PR ``base.ref`` /
    PR ``base.ref`` / 目标分支的 tip →（目标分支在仓库中不存在时）仓库默认分支 tip 或
    main/master 别名分支 tip → 已有快照。命中返回 ``resolved_snapshot_fields``（已清除 unresolved/error），并在来源
    PR 可知时附带 ``target_base_sha_pr``；全部失败把低层错误归并为
    ``no_associated_pr`` / ``pr_base_missing`` / ``vcs_error``；失败态若
    ``target_base_ref`` 为空，用默认分支作候选提示（sha 仍为空、unresolved 保持真）。
    PR ``base.ref`` / 目标分支的 tip → 已有快照。命中返回 ``resolved_snapshot_fields``
    （已清除 unresolved/error），并在来源 PR 可知时附带 ``target_base_sha_pr``；
    全部失败把低层错误归并为 ``target_branch_unresolved`` / ``no_associated_pr`` /
    ``pr_base_missing`` / ``vcs_error``，**不回落到仓库默认分支**；失败态若
    ``target_base_ref`` 为空，用默认分支作候选提示
    （sha 仍为空、unresolved 保持真）。

    ``not_applicable=True`` 时（非代码/文档类卡片，Issue ）直接返回显式
    not_applicable 字段并短路整条解析链；不进入 open PR / 分支 tip 查询。

    ``associated_pr_number`` 为调用方已知的关联 PR（显式派发 PR 或 open PR 预检结果），
    ``associated_pr_error`` 为查询该 PR 时的低层错误（由本函数统一归类，调用方不再各自
    判定 VCS 语义）；``branch_resolver(repo_key, branch) -> {sha, ref, source, error}`` 可注入，
    默认 ``repogit.resolve_branch_tip_sha``；``open_pr_resolver(repo_key, issue_number)
    -> {base_sha, base_ref, ...}`` 默认不启用，由派发/只读入口显式传入。
    Issue ：``empty_repo_probe(repo_key) -> bool | None`` 探测远端是否无任何
    引用；未提供目标分支时命中空仓也返回确定性 ``empty_repo`` 而非 unresolved。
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
    # 同 Issue 的在途 open PR 是建 PR 卡最确定的 base 来源，其 base.ref
    # 优先于场景 work branch；同 Issue open PR 预检缺失且场景未配 work branch 时落
    # unresolved。
    if open_pr_resolver is not None and str(issue_number or "").strip():
        try:
            _open_pr = open_pr_resolver(repo_key, issue_number) or {}
            _precheck_error = str(_open_pr.get("error") or "").strip()
        except Exception as exc:  # noqa: BLE001 - 预检失败继续走分支 tip
            _precheck_error = f"open_pr_precheck_unavailable: {exc}"
            _open_pr = {}
        if _precheck_error:
            log.warning(f"a2a sha authority: open PR precheck unavailable "
                         f"repo={repo_key} issue={issue_number}: "
                         f"{_precheck_error[:160]}")
        _open_pr_no = normalize_pr_ref(_open_pr.get("pr_number"))
        _open_ref = str(_open_pr.get("base_ref") or "").strip()
        _open_sha = str(_open_pr.get("base_sha") or "").strip()
        if _open_pr_no or _open_sha or _open_ref:
            has_associated_pr = True
            source_pr = source_pr or _open_pr_no
        if _open_sha:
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
            except Exception:
                _resolver = None
                branch_error = "vcs_unreachable"
        if _resolver is not None:
            try:
                tip = _resolver(repo_key, ref) or {}
            except Exception as exc:
                tip = {"sha": "", "error": "vcs_unreachable", "detail": str(exc)}
            if str(tip.get("sha") or "").strip():
                _tip_source = str(tip.get("source") or SOURCE_BRANCH_TIP)
                return _with_source_pr(resolved_snapshot_fields(
                    tip["sha"], str(tip.get("ref") or ref).strip(),
                    _tip_source, stamp), source_pr, _tip_source)
            branch_error = str(tip.get("error") or "target_branch_not_found")
            if (tip.get(EMPTY_REPO_FIELD)
                    or branch_error == ERROR_EMPTY_REPO):
                # ：空仓是无引用合法初始态，不是 target_base_sha_unresolved。
                return empty_repo_snapshot_fields(
                    str(tip.get("ref") or ref).strip(), stamp)
            if branch_error == ERROR_TARGET_BRANCH_NOT_FOUND:
                # 目标分支在仓库里不存在时兜底：回落仓库默认分支（如 main -> master），
                # 并尝试 main/master 互为别名，避免基线 sha 解析卡死；
                # 实际使用的分支写入 target_base_ref。
                _fallbacks = []
                if default_branch_resolver is not None:
                    try:
                        _default_ref = str(default_branch_resolver(repo_key) or "").strip()
                    except Exception:
                        _default_ref = ""
                    if _default_ref and _default_ref != ref:
                        _fallbacks.append(_default_ref)
                _alias = {"main": "master", "master": "main"}.get(
                    ref.strip().lower(), "")
                if _alias and _alias != ref and _alias not in _fallbacks:
                    _fallbacks.append(_alias)
                for _fb_ref in _fallbacks:
                    try:
                        _fb_tip = _resolver(repo_key, _fb_ref) or {}
                    except Exception as exc:
                        _fb_tip = {"error": f"vcs_unreachable: {exc}"}
                    _fb_sha = str(_fb_tip.get("sha") or "").strip()
                    if _fb_sha:
                        log.info(f"target branch {ref} not found repo={repo_key}, "
                                 f"fallback to branch {_fb_ref}")
                        _fb_src = str(_fb_tip.get("source") or SOURCE_BRANCH_TIP)
                        return _with_source_pr(resolved_snapshot_fields(
                            _fb_sha, str(_fb_tip.get("ref") or _fb_ref).strip(),
                            _fb_src, stamp), source_pr, _fb_src)
    else:
        branch_error = ERROR_TARGET_BRANCH_UNRESOLVED
    existing = str(existing_base_sha or "").strip()
    if existing:
        return _with_source_pr(resolved_snapshot_fields(
            existing, str(existing_base_ref or ref).strip(),
            SOURCE_EXISTING_SNAPSHOT, stamp), source_pr, SOURCE_EXISTING_SNAPSHOT)
    if not ref:
        _probe = empty_repo_probe
        if _probe is None:
            try:
                from src.domains.runtime.engine.repogit import (
                    repo_remote_is_empty as _probe,
                )
            except Exception:  # noqa: BLE001 - probe unavailable stays unresolved
                _probe = None
        if _probe is not None:
            try:
                if _probe(repo_key) is True:
                    return empty_repo_snapshot_fields(
                        str(existing_base_ref or "").strip(), stamp)
            except Exception:  # noqa: BLE001 - probe failure is not empty
                _probe = None
    out = snapshot_fields("", ref, source=SOURCE_UNRESOLVED, resolved_at=stamp)
    if not str(out.get(SNAPSHOT_REF_FIELD) or "").strip() \
            and default_branch_resolver is not None:
        try:
            _candidate = str(default_branch_resolver(repo_key) or "").strip()
        except Exception:
            _candidate = ""
        if _candidate:
            out[SNAPSHOT_REF_FIELD] = _candidate
    # 关联 PR 查询失败是 VCS 异常：分支 tip 同样不可得时不能落 no_associated_pr
    # （下游会误判「无关联 PR」），必须归到 vcs_error。同 Issue open PR 预检失败
    # 仅代表该辅助来源不可用，保留真实原因并继续以分支 tip / 既有快照为主。
    failure_error = branch_error or ERROR_NO_BASE_SHA
    if associated_pr_error and classify_base_sha_error(
            associated_pr_error, has_associated_pr=has_associated_pr) == ERROR_VCS:
        failure_error = associated_pr_error
    _has_open_pr_context = bool(str(issue_number or "").strip()) or open_pr_resolver is not None
    if (not has_associated_pr and not _has_open_pr_context
            and failure_error == ERROR_TARGET_BRANCH_NOT_FOUND):
        failure_error = ERROR_NO_BASE_SHA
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
        return {"context": text, **not_applicable_snapshot_fields(
            str(target_branch or "").strip(), resolved_at=resolved_at)}
    if not pr:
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
        if out.get(SNAPSHOT_FIELD) and SNAPSHOT_PR_FIELD not in out:
            out[SNAPSHOT_PR_FIELD] = ""
        return out
    context_sha = extract_reference_sha(text)
    try:
        from src.domains.runtime.engine.repogit import is_inspector_agent
        inspector = bool(is_inspector_agent(agent_name))
    except Exception:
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
            try:
                from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
                    _LIVE_HEAD_ATTEMPTS as _ATTEMPTS)
            except Exception:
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
    except Exception as exc:
        error = f"pr_query_failed: {exc}"
        base_sha, base_ref = "", ""

    anchor_sha = str(delivery_anchor_sha or "").strip()
    if anchor_sha:
        delivery_sha = anchor_sha
        error = ""

    base_source = SOURCE_API
    base_error = ""
    base_ref_out = base_ref
    base_pr = pr
    base_empty = False
    if capture_base and not base_sha:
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
            base_pr = str(_resolved.get(SNAPSHOT_PR_FIELD) or "")
        elif _resolved.get(EMPTY_REPO_FIELD):
            base_empty = True
            base_ref_out = str(_resolved.get(SNAPSHOT_REF_FIELD) or base_ref)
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
    if capture_base:
        if base_sha:
            fields.update(resolved_snapshot_fields(
                base_sha, base_ref, base_source, resolved_at=resolved))
            _with_source_pr(fields, base_pr, base_source)
            if SNAPSHOT_PR_FIELD not in fields:
                fields[SNAPSHOT_PR_FIELD] = ""
        elif base_empty:
            fields.update(empty_repo_snapshot_fields(base_ref_out, resolved))
        else:
            fields.update(snapshot_fields(base_sha, base_ref_out,
                                          resolved_at=resolved))
            fields[SNAPSHOT_ERROR_FIELD] = base_error or ERROR_NO_BASE_SHA
    if delivery_ref:
        fields["delivery_ref"] = delivery_ref
        # ：显式携带 PR head ref，供下游工具核对本地分支与目标一致性。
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
            "empty_repo", "base_sha_mismatch",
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
        "reviewed_head_sha": str(payload.get("reviewed_head_sha")
                                 or payload.get("_reviewed_head_sha") or ""),
        "target_base_sha": str(payload.get("target_base_sha") or ""),
        "target_base_ref": str(payload.get("target_base_ref") or ""),
        "target_base_sha_source": str(payload.get("target_base_sha_source") or ""),
        "target_base_sha_pr": str(payload.get("target_base_sha_pr") or ""),
        "target_base_sha_at": str(payload.get("target_base_sha_at") or ""),
        "target_base_sha_error": str(payload.get("target_base_sha_error") or ""),
        "target_base_sha_unresolved": bool(payload.get("target_base_sha_unresolved")),
        "target_base_sha_not_applicable": bool(
            payload.get("target_base_sha_not_applicable")),
        "empty_repo": bool(payload.get("empty_repo")),
        "base_sha_mismatch": bool(payload.get("base_sha_mismatch")),
        "base_sha_snapshot": str(payload.get("base_sha_snapshot") or ""),
        "base_sha_live": str(payload.get("base_sha_live") or ""),
        "base_sha_mismatch_reason": str(payload.get("base_sha_mismatch_reason") or ""),
        "base_sha_mismatch_at": str(payload.get("base_sha_mismatch_at") or ""),
        "base_sha_redispatched": bool(payload.get("base_sha_redispatched")),
        # ：基线三元一致性解析标注（冲突 / 未声明 / sha 不可解析）。
        "baseline_reason": str(payload.get("baseline_reason") or ""),
        "baseline_source": str(payload.get("baseline_source") or ""),
        "baseline_conflict": bool(payload.get("baseline_conflict")),
        "baseline_values": payload.get("baseline_values") or {},
        "baseline_priority": str(payload.get("baseline_priority") or ""),
    }
