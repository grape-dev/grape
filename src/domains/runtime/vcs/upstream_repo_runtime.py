"""上游仓库不可用的运行时适配（Issue #7713）。

kernel 层保持纯分类/包络；本模块负责解析仓库凭据、派发前置预检与审计留痕。
"""
from __future__ import annotations

from src.kernel.config import log
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile
from src.kernel.upstream_repo import (
    FAILURE_CATEGORY_UPSTREAM_REPO,
    FAILURE_LAYER_DISPATCH,
    UPSTREAM_REPO_UNAVAILABLE,
    build_error_payload,
    classify,
    failure_enrichment,
    is_upstream_repo_unavailable,
    patch_delivery_plan,
    precheck_dispatch_repo as _kernel_precheck,
    probe_repo_reachable as _kernel_probe,
    recovery_guidance,
    _DEFAULT_PROBE_TIMEOUT,
)


def resolve_repo_api_token(repo_key: str) -> str:
    try:
        from src.domains.runtime.pipeline.event_pipeline import _get_repo_api_token
        return _get_repo_api_token(repo_key) or ""
    except Exception:
        return ""


def probe_repo_reachable(repo_key: str, *, token: str = "",
                         timeout: float = _DEFAULT_PROBE_TIMEOUT,
                         runner=None) -> dict:
    # A13: trace + profile for upstream repo probe (runtime adapter)
    with feature_span("upstream_repo_runtime.probe", {"repo_key": str(repo_key)[:60]}), \
         feature_profile({"feature": "upstream_repo", "operation": "probe"}):
        return _kernel_probe(repo_key, token=token, timeout=timeout, runner=runner)


def precheck_dispatch_repo(repo_key: str, agent_type: str = "", *, token=None,
                           probe=None, resolve_token=None) -> "dict | None":
    # A13: trace + profile for dispatch precheck
    with feature_span("upstream_repo_runtime.precheck",
                      {"repo_key": str(repo_key)[:60], "agent": str(agent_type)[:30]}), \
         feature_profile({"feature": "upstream_repo", "operation": "precheck"}):
        _token = token
        if _token is None and probe is None:
            _resolver = resolve_token or resolve_repo_api_token
            try:
                _token = _resolver(repo_key) or ""
            except Exception:
                _token = ""
        return _kernel_precheck(repo_key, agent_type, token=_token, probe=probe,
                                resolve_token=resolve_token)


def observe_upstream_repo_unavailable(repo_key: str, *, source: str = "",
                                      payload: dict | None = None,
                                      evidence: str = "") -> dict:
    payload = payload or {}
    from src.kernel.upstream_repo import observe_upstream_repo_unavailable as _obs
    result = _obs(repo_key, source=source, payload=payload, evidence=evidence)
    try:
        from src.domains.mgmt.public import log_audit
        log_audit(
            "upstream_repo_unavailable",
            detail={
                "repo_key": str(repo_key or payload.get("repo_key") or ""),
                "source": source,
                "reason": payload.get("reason") or "",
                "http_status": payload.get("http_status") or 0,
                "vcs_error_code": payload.get("vcs_error_code") or "",
                "ledger_vcs_mismatch": bool(payload.get("ledger_vcs_mismatch")),
                "evidence": str(evidence or "")[:300],
                "observed_at": result.get("observed_at") or "",
            })
    except Exception as exc:
        log.warning(f"upstream_repo observe audit failed repo={repo_key}: {exc}")
    return result
