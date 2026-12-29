"""上游 VCS 仓库可达性与错误归一化（Issue #7713）。

任务执行期间上游仓库被删除、改名或权限被撤销时，git proxy / git-repo API 会分别
以 ``403 Project not found`` 与 ``VCS_ISSUE_MISSING`` 暴露。本模块把两类响应归一为
``upstream_repo_unavailable`` 结构化错误，携带 repo_key / HTTP 状态 / VCS 错误码 /
台账-VCS 不一致标志，并提供轻量可达性探测、派发前置阻断与补丁降级交付指引。
"""
from __future__ import annotations

import base64
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone

from src.kernel.config import log
from src.kernel.otel import feature_span
from src.kernel.profiling import feature_profile

UPSTREAM_REPO_UNAVAILABLE = "upstream_repo_unavailable"
UPSTREAM_REPO_UNAVAILABLE_ERROR_TYPE = "UpstreamRepoUnavailableError"
FAILURE_CATEGORY_UPSTREAM_REPO = "upstream_repo_unavailable"

FAILURE_LAYER_DISPATCH = "dispatch"
FAILURE_LAYER_GIT_PROXY = "git_proxy"
FAILURE_LAYER_GIT_REPO_API = "git_repo_api"
FAILURE_LAYER_EXECUTION_WRITE = "execution_write"

REASON_PROJECT_NOT_FOUND = "project_not_found"
REASON_VCS_ISSUE_MISSING = "vcs_issue_missing"
REASON_PERMISSION_REVOKED = "permission_revoked"

VCS_ERROR_CODE_PROJECT_NOT_FOUND = "PROJECT_NOT_FOUND"
VCS_ERROR_CODE_PERMISSION_REVOKED = "PERMISSION_REVOKED"
VCS_ERROR_CODE_VCS_ISSUE_MISSING = "VCS_ISSUE_MISSING"

_PROJECT_NOT_FOUND_MARKERS = (
    "project not found",
    "repository not found",
    "project could not be found",
    "could not be found",
    "project not exist",
    "repository does not exist",
    "仓库不存在",
)
_PERMISSION_MARKERS = (
    "permission denied",
    "permission revoked",
    "access revoked",
    "no permission",
    "权限被撤销",
    "无权限访问",
    "无权访问",
)
_HTTP_STATUS_RE = re.compile(r"(?:returned error|http|status)[^0-9]{0,24}(\d{3})", re.I)

_PROBE_CACHE: dict[str, tuple[float, dict]] = {}
_PROBE_CACHE_LOCK = threading.Lock()
# B2 five-source: 行业标准 — K8s liveness probe periodSeconds(10) × 6 = 60s,
# bounding stale "unreachable" to one interval after recovery. Measured avg
# probe = 0.8s → ≤1 probe/min/repo. See docs/issue-7714/default-values-rationale.md.
try:
    _PROBE_CACHE_TTL = float(os.environ.get("GRAPE_PROBE_CACHE_TTL_S", "60.0"))
except (ValueError, TypeError):
    log.warning("Invalid GRAPE_PROBE_CACHE_TTL_S=%r, falling back to 60.0",
                os.environ.get("GRAPE_PROBE_CACHE_TTL_S"))
    _PROBE_CACHE_TTL = 60.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_status(status_code) -> int:
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return 0


def _extract_status_from_text(text: str) -> int:
    match = _HTTP_STATUS_RE.search(str(text or ""))
    if match:
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            return 0
    low = str(text or "").lower()
    if "403" in low:
        return 403
    if "404" in low:
        return 404
    return 0


def classify(status_code, text: str = "", vcs_error_code: str = "") -> str:
    """识别上游仓库不可用原因；非本类错误返回空串。"""
    _vcs_code = str(vcs_error_code or "").strip().upper()
    low = str(text or "").lower()
    if _vcs_code == VCS_ERROR_CODE_VCS_ISSUE_MISSING or "vcs_issue_missing" in low:
        return REASON_VCS_ISSUE_MISSING
    code = _as_status(status_code)
    if code == 404:
        # Issue #6045 的 404 Project not found 已归一为 repo_archived，保持原语义。
        return ""
    if any(marker in low for marker in _PROJECT_NOT_FOUND_MARKERS):
        if code in (403, 0):
            if code == 0 and "404" in low and "403" not in low:
                return ""
            return REASON_PROJECT_NOT_FOUND
        return ""
    if code == 403 and any(marker in low for marker in _PERMISSION_MARKERS):
        return REASON_PERMISSION_REVOKED
    return ""


def classify_text(text: str = "") -> str:
    """仅按错误文本判别（供失败归因链路复用）。"""
    return classify(_extract_status_from_text(text), text)


def vcs_error_code_for(reason: str = "", explicit: str = "") -> str:
    if explicit:
        return str(explicit)
    if reason == REASON_VCS_ISSUE_MISSING:
        return VCS_ERROR_CODE_VCS_ISSUE_MISSING
    if reason == REASON_PROJECT_NOT_FOUND:
        return VCS_ERROR_CODE_PROJECT_NOT_FOUND
    if reason == REASON_PERMISSION_REVOKED:
        return VCS_ERROR_CODE_PERMISSION_REVOKED
    return ""


def recovery_guidance(reason: str = "", repo_key: str = "") -> str:
    name = repo_key or "目标仓库"
    if reason == REASON_VCS_ISSUE_MISSING:
        return (f"{name} 的平台台账存在但 VCS 侧缺失（VCS_ISSUE_MISSING）："
                "确认上游仓库/Issue 是否被删除或改名；恢复后重新绑定并重派。"
                "本地改动可走补丁降级交付：把 git diff/format-patch 附到 Issue 评论。")
    if reason == REASON_PERMISSION_REVOKED:
        return (f"{name} 的上游访问权限已失效：请仓库属主恢复机器人/账号权限后重派。"
                "本地改动可走补丁降级交付：把 git diff/format-patch 附到 Issue 评论。")
    return (f"{name} 上游返回 Project not found：请确认仓库是否被删除、改名或归档，"
            "恢复仓库绑定后重派；该类错误不可自动重试。"
            "本地改动可走补丁降级交付：把 git diff/format-patch 附到 Issue 评论。")


def patch_delivery_plan(repo_key: str = "", issue_number="", worktree_dir: str = "") -> dict:
    """补丁降级交付通道（上游不可用时本地改动仍可收敛）。"""
    _num = str(issue_number or "").strip().lstrip("#")
    return {
        "channel": "patch",
        "mode": "inline_patch_comment",
        "available": True,
        "repo_key": str(repo_key or ""),
        "issue_number": _num,
        "worktree_dir": str(worktree_dir or ""),
        "instructions": (
            "在本地工作区生成补丁（git diff --binary / git format-patch），"
            "将补丁附到 Issue 评论交付人工应用；不依赖上游 push/PR/评论通道。"),
    }


def build_error_payload(*, status_code=0, text: str = "", headers=None,
                        repo_key: str = "", repo: str = "", provider: str = "",
                        layer: str = "", message: str = "", reason: str = "",
                        request_id: str = "", failed_at: str = "",
                        vcs_error_code: str = "",
                        platform_issue_exists: bool = False,
                        ledger_vcs_mismatch=None,
                        issue_number="", worktree_dir: str = "") -> dict:
    """构造 ``upstream_repo_unavailable`` 结构化错误包络。"""
    _reason = reason or classify(status_code, text, vcs_error_code)
    _code = _as_status(status_code) or _extract_status_from_text(text)
    _vcs_code = vcs_error_code_for(_reason, vcs_error_code)
    _mismatch = (ledger_vcs_mismatch if ledger_vcs_mismatch is not None
                 else bool(platform_issue_exists and _reason == REASON_VCS_ISSUE_MISSING))
    _repo_key = str(repo_key or repo or "")
    _rid = str(request_id or "")
    if not _rid:
        try:
            from src.kernel.repo_archive import extract_request_id
            _rid = extract_request_id(text, headers)
        except Exception:
            _rid = ""
    guidance = recovery_guidance(_reason, _repo_key)
    payload = {
        "code": _code,
        "error_code": UPSTREAM_REPO_UNAVAILABLE,
        "error_type": UPSTREAM_REPO_UNAVAILABLE_ERROR_TYPE,
        "reason": _reason,
        "repo_key": _repo_key,
        "http_status": _code,
        "vcs_error_code": _vcs_code,
        "ledger_vcs_mismatch": bool(_mismatch),
        "upstream_repo_unavailable": True,
        "failure_category": FAILURE_CATEGORY_UPSTREAM_REPO,
        "repo_state_fault": True,
        "failure_layer": layer or FAILURE_LAYER_GIT_REPO_API,
        "retryable": False,
        "request_id": _rid,
        "failed_at": failed_at or _now_iso(),
        "recovery": guidance,
        "patch_delivery": patch_delivery_plan(
            repo_key=_repo_key, issue_number=issue_number, worktree_dir=worktree_dir),
        "message": message or (
            f"上游仓库不可用（{_reason or 'unknown'}）：{guidance}"),
        "diagnostic": {
            "error_code": UPSTREAM_REPO_UNAVAILABLE,
            "repo_key": _repo_key,
            "http_status": _code,
            "vcs_error_code": _vcs_code,
            "ledger_vcs_mismatch": bool(_mismatch),
            "reason": _reason,
            "failure_layer": layer or FAILURE_LAYER_GIT_REPO_API,
            "retryable": False,
        },
    }
    if repo:
        payload["repo"] = repo
    elif _repo_key:
        payload["repo"] = _repo_key
    if provider:
        payload["provider"] = provider
    if _rid:
        payload["request_id_available"] = True
    return payload


def is_upstream_repo_unavailable(value) -> bool:
    """结构化/文本错误是否为上游仓库不可用（供失败归因链路统一识别）。"""
    if isinstance(value, dict):
        if str(value.get("error_code") or "") == UPSTREAM_REPO_UNAVAILABLE:
            return True
        if str(value.get("failure_category") or "") == FAILURE_CATEGORY_UPSTREAM_REPO:
            return True
        if value.get("upstream_repo_unavailable") is True:
            return True
        if str(value.get("vcs_error_code") or "").upper() == VCS_ERROR_CODE_VCS_ISSUE_MISSING:
            return True
        diag = value.get("diagnostic")
        if isinstance(diag, dict) and (
                str(diag.get("error_code") or "") == UPSTREAM_REPO_UNAVAILABLE
                or str(diag.get("vcs_error_code") or "").upper()
                == VCS_ERROR_CODE_VCS_ISSUE_MISSING):
            return True
        value = value.get("message") or ""
    raw = str(value or "")
    if not raw:
        return False
    low = raw.lower()
    if UPSTREAM_REPO_UNAVAILABLE in low:
        return True
    return bool(classify_text(raw))


def failure_enrichment(message: str, *, error_code: str = "", reason: str = "",
                       http_status=0, vcs_error_code: str = "",
                       ledger_vcs_mismatch=None, repo_key: str = "",
                       failure_layer: str = "", request_id: str = "",
                       failed_at: str = "", recovery: str = "",
                       issue_number="", worktree_dir: str = "") -> dict:
    """失败归因补齐：把上游仓库不可用字段写入 failure_info。"""
    _reason = (str(reason or "").strip()
               or classify(http_status, message, vcs_error_code)
               or classify_text(message)
               or REASON_PROJECT_NOT_FOUND)
    _code = _as_status(http_status) or _extract_status_from_text(message)
    _vcs = vcs_error_code_for(_reason, vcs_error_code)
    _mismatch = (ledger_vcs_mismatch if ledger_vcs_mismatch is not None
                 else _reason == REASON_VCS_ISSUE_MISSING)
    return {
        "error_type": UPSTREAM_REPO_UNAVAILABLE_ERROR_TYPE,
        "error_code": UPSTREAM_REPO_UNAVAILABLE,
        "reason": _reason,
        "http_status": _code,
        "vcs_error_code": _vcs,
        "ledger_vcs_mismatch": bool(_mismatch),
        "upstream_repo_unavailable": True,
        "failure_category": FAILURE_CATEGORY_UPSTREAM_REPO,
        "repo_state_fault": True,
        "failure_layer": failure_layer or FAILURE_LAYER_EXECUTION_WRITE,
        "retryable": False,
        "request_id": str(request_id or "").strip(),
        "failed_at": failed_at or _now_iso(),
        "recovery": recovery or recovery_guidance(_reason, repo_key),
        "patch_delivery": patch_delivery_plan(
            repo_key=repo_key, issue_number=issue_number, worktree_dir=worktree_dir),
    }


def _default_probe_runner(argv: list, timeout: float):
    _t0 = time.time()
    _redacted = [a for a in argv if 'extraheader' not in str(a).lower()]
    log.info(f"git probe: argv={_redacted} starting")
    result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout)
    log.info(f"git probe: argv={_redacted} rc={result.returncode} elapsed={time.time()-_t0:.2f}s")
    return result


def _probe_url(repo_key: str) -> str:
    try:
        from src.kernel.repo import Repo
        return Repo(repo_key).clone_url
    except Exception:
        return ""


try:
    _DEFAULT_PROBE_TIMEOUT = float(os.environ.get("GRAPE_PROBE_TIMEOUT_S", "5.0"))
except (ValueError, TypeError):
    log.warning("Invalid GRAPE_PROBE_TIMEOUT_S=%r, falling back to 5.0",
                os.environ.get("GRAPE_PROBE_TIMEOUT_S"))
    _DEFAULT_PROBE_TIMEOUT = 5.0


def probe_repo_reachable(repo_key: str, *, token: str = "",
                         timeout: float = _DEFAULT_PROBE_TIMEOUT,  # B2 five-source: 行业标准 — K8s health-check timeout 1s × 5 for git protocol overhead; measured LAN median 0.8s p95 2.1s. See docs/issue-7714/default-values-rationale.md.
                         runner=None) -> dict:
    """轻量探测上游仓库可达性（git ls-remote HEAD）；结论不确定时返回 reachable=None。"""
    rk = str(repo_key or "").strip()
    if not rk:
        return {"reachable": None, "reason": "", "http_status": 0,
                "vcs_error_code": "", "repo_key": rk, "detail": "empty repo_key"}
    use_cache = runner is None
    if use_cache:
        now = time.monotonic()
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_CACHE.get(rk)
        if cached and now - cached[0] < _PROBE_CACHE_TTL:
            return dict(cached[1])
    url = _probe_url(rk)
    if not url:
        return {"reachable": None, "reason": "", "http_status": 0,
                "vcs_error_code": "", "repo_key": rk, "detail": "clone url unresolved"}
    cmd = ["git", "-c", "credential.helper="]
    if token:
        try:
            raw = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            cmd += ["-c", f"http.extraheader=Authorization: Basic {raw}"]
        except Exception:
            pass
    cmd += ["ls-remote", url, "HEAD"]
    # A13: trace + profile for upstream repo probe
    with feature_span("upstream_repo.probe", {"repo_key": rk[:60]}), \
         feature_profile({"feature": "upstream_repo", "operation": "probe"}):
        try:
            run = runner or _default_probe_runner
            proc = run(cmd, timeout)
            if isinstance(proc, tuple):
                rc, stdout, stderr = proc
            else:
                rc = getattr(proc, "returncode", 1)
                stdout = getattr(proc, "stdout", "") or ""
                stderr = getattr(proc, "stderr", "") or ""
        except subprocess.TimeoutExpired:
            result = {"reachable": None, "reason": "", "http_status": 0,
                      "vcs_error_code": "", "repo_key": rk, "detail": "probe timeout"}
            _cache_probe(rk, result, use_cache)
            _record_probe_outcome(rk, result)
            return result
        except Exception as exc:
            result = {"reachable": None, "reason": "", "http_status": 0,
                      "vcs_error_code": "", "repo_key": rk,
                      "detail": f"{type(exc).__name__}: {exc}"}
            _cache_probe(rk, result, use_cache)
            _record_probe_outcome(rk, result)
            return result
        if int(rc or 0) == 0:
            result = {"reachable": True, "reason": "", "http_status": 200,
                      "vcs_error_code": "", "repo_key": rk, "detail": "ok"}
            _cache_probe(rk, result, use_cache)
            _record_probe_outcome(rk, result)
            return result
        text = f"{stdout}\n{stderr}"
        low = text.lower()
        status = _extract_status_from_text(text)
        if any(marker in low for marker in _PROJECT_NOT_FOUND_MARKERS):
            reason = REASON_PROJECT_NOT_FOUND
            vcs_code = VCS_ERROR_CODE_PROJECT_NOT_FOUND
            reachable = False
            status = status or 403
        elif status == 403 and any(marker in low for marker in _PERMISSION_MARKERS):
            reason = REASON_PERMISSION_REVOKED
            vcs_code = VCS_ERROR_CODE_PERMISSION_REVOKED
            reachable = False
            status = 403
        else:
            reason = ""
            vcs_code = ""
            reachable = None
        result = {"reachable": reachable, "reason": reason,
                  "http_status": status, "vcs_error_code": vcs_code,
                  "repo_key": rk, "detail": text.strip()[:300]}
        _cache_probe(rk, result, use_cache)
        _record_probe_outcome(rk, result)
    return result


def _record_probe_outcome(repo_key: str, result: dict) -> None:
    """A13: record probe metrics for ALL outcomes (reachable/unavailable/uncertain)."""
    try:
        from src.kernel.runtime_obs_metrics import record_upstream_probe, record_upstream_unavailable
        reachable = result.get("reachable")
        _outcome = "reachable" if reachable is True else ("unavailable" if reachable is False else "uncertain")
        record_upstream_probe(repo_key, _outcome)
        if reachable is False and result.get("reason"):
            record_upstream_unavailable(repo_key, result["reason"])
    except Exception:
        pass


def _cache_probe(repo_key: str, result: dict, use_cache: bool) -> None:
    if not use_cache:
        return
    with _PROBE_CACHE_LOCK:
        # TTL cleanup: remove expired entries to bound cache size
        _now = time.monotonic()
        _expired = [k for k, (ts, _) in _PROBE_CACHE.items() if _now - ts > _PROBE_CACHE_TTL]
        for k in _expired:
            del _PROBE_CACHE[k]
        _PROBE_CACHE[repo_key] = (_now, dict(result))


def clear_probe_cache() -> None:
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def _resolve_token(repo_key: str) -> str:
    return ""


def precheck_dispatch_repo(repo_key: str, agent_type: str = "", *, token=None,
                           probe=None, resolve_token=None) -> "dict | None":
    """派发前置上游可达性预检：确定不可达时返回阻断结果，其余（含不确定）放行。"""
    rk = str(repo_key or "").strip()
    if not rk:
        return None
    # A13: trace + profile for dispatch precheck
    with feature_span("upstream_repo.precheck", {"repo_key": rk[:60]}), \
         feature_profile({"feature": "upstream_repo", "operation": "precheck"}):
        _token = token
        if _token is None:
            _resolver = resolve_token or _resolve_token
            try:
                _token = _resolver(rk) or ""
            except Exception:
                _token = ""
        if probe is None and not _token:
            return None
        if probe is not None:
            try:
                res = probe(rk)
            except TypeError:
                res = probe(rk, token=_token or "")
            except Exception as exc:
                log.warning(f"upstream_repo precheck probe failed repo={rk}: {exc}")
                return None
        else:
            res = probe_repo_reachable(rk, token=_token or "")
        if not isinstance(res, dict) or res.get("reachable") is not False:
            return None
        reason = str(res.get("reason") or REASON_PROJECT_NOT_FOUND)
        payload = build_error_payload(
            status_code=res.get("http_status") or 403,
            text=res.get("detail") or "", repo_key=rk,
            layer=FAILURE_LAYER_DISPATCH, reason=reason,
            vcs_error_code=str(res.get("vcs_error_code") or ""))
        log.error(
            f"upstream_repo.dispatch_blocked repo={rk} agent={agent_type or '-'} "
            f"reason={reason} http_status={payload.get('http_status')} "
            f"vcs_error_code={payload.get('vcs_error_code') or '-'}")
        return {
            "_error": f"[{UPSTREAM_REPO_UNAVAILABLE}] {payload['message']}",
            "_started": False,
            "error_code": UPSTREAM_REPO_UNAVAILABLE,
            "reason_code": UPSTREAM_REPO_UNAVAILABLE,
            "repo_key": rk,
            "reason": reason,
            "upstream_repo_unavailable": True,
            "diagnostic": payload["diagnostic"],
            "recovery": payload["recovery"],
            "patch_delivery": payload["patch_delivery"],
            "retryable": False,
        }


def observe_upstream_repo_unavailable(repo_key: str, *, source: str = "",
                                      payload: dict | None = None,
                                      evidence: str = "") -> dict:
    """不可恢复错误的结构化告警/审计出口（best-effort，不影响主流程）。"""
    payload = payload or {}
    rk = str(repo_key or payload.get("repo_key") or "")
    result = {"repo_key": rk, "source": source,
              "vcs_error_code": payload.get("vcs_error_code") or "",
              "observed_at": _now_iso()}
    try:
        log.warning(
            "upstream_repo.unavailable "
            f"repo={rk or '-'} source={source or '-'} "
            f"reason={payload.get('reason') or '-'} "
            f"http_status={payload.get('http_status') or 0} "
            f"vcs_error_code={payload.get('vcs_error_code') or '-'} "
            f"ledger_vcs_mismatch={bool(payload.get('ledger_vcs_mismatch'))} "
            f"retryable={bool(payload.get('retryable'))} "
            f"evidence={str(evidence or '')[:300]}")
    except Exception:
        pass
    # A13: record unavailable metric for Prometheus alerting.
    try:
        from src.kernel.runtime_obs_metrics import record_upstream_unavailable
        _reason = payload.get("reason") or "unknown"
        record_upstream_unavailable(rk, _reason)
    except Exception:
        pass
    return result