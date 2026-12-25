from __future__ import annotations

import json
import os
import re
import threading
import time
import contextvars as _contextvars
from typing import Any

from fastapi import HTTPException

from src.kernel.config import log
from src.kernel.credential_errors import (
    attribute_message,
    auth_failure_fields,
)
from src.domains.mgmt.user.repo_manager import (
    UpstreamAPIError,
    UpstreamTimeoutError,
)
from src.domains.runtime.vcs.providers import _MODULES as _PROVIDER_MODULES


def _provider_module(provider: str):
    mod = _PROVIDER_MODULES.get(provider)
    if mod is not None:
        return mod
    try:
        from src.domains.runtime.vcs.providers import module_for
        return module_for(provider)
    except Exception:
        return None


def _strip_owner_prefix(provider: str, owner: str) -> str:
    _owner = str(owner or "")
    _prefix = f"{provider}:"
    if _prefix and _owner.startswith(_prefix):
        return _owner[len(_prefix):]
    return _owner


def _repo_key_for(provider: str, owner: str, repo: str) -> str:
    from src.kernel.repo_key import to_repo_key
    _bare = _strip_owner_prefix(provider, owner)
    if provider:
        return to_repo_key(f"{provider}:{_bare}/{repo}")
    return to_repo_key(f"{_bare}/{repo}")


def _quote_owner_repo(owner: str, repo: str, provider: str) -> tuple[str, str]:
    import urllib.parse
    return (urllib.parse.quote(_strip_owner_prefix(provider, owner), safe=""),
            urllib.parse.quote(str(repo or ""), safe=""))


_REPO_PATH_CTX: "_contextvars.ContextVar[tuple]" = _contextvars.ContextVar(
    "git_repo_path", default=())


def _repo_case_mismatch_hint() -> str:
    try:
        provider, owner, repo = _REPO_PATH_CTX.get()
    except Exception:
        return ""
    if not provider or not owner or not repo:
        return ""
    try:
        from src.kernel.repo_key import (parse_repo_key, repo_keys_ci, resolve_repo_key_ci)
        _key = _repo_key_for(provider, owner, repo)
        resolved = resolve_repo_key_ci(_key)
        if not resolved:
            _keys = repo_keys_ci(_key)
            if len(_keys) > 1:
                _names = ", ".join(
                    f"{_o}/{_r}" for _o, _r in
                    (parse_repo_key(_k)[1:] for _k in sorted(_keys)))
                return (f"仓库路径存在大小写歧义：请求 {owner}/{repo} 命中多个仅大小写"
                        f"不同的登记仓库：{_names}；请使用完整实际路径")
            return ""
        _, actual_owner, actual_repo = parse_repo_key(resolved)
        actual = f"{actual_owner}/{actual_repo}"
        if not actual or actual == f"{owner}/{repo}":
            return ""
        return (f"仓库路径大小写与实际不一致：请求 {owner}/{repo}，实际路径为 {actual}"
                f"（请使用实际大小写路径）")
    except Exception:
        return ""


_REPO_404_BREAKER_THRESHOLD = max(1, int(os.environ.get("GRAPE_REPO_404_BREAKER_THRESHOLD", "3")))


_REPO_404_BREAKER_WINDOW_S = float(os.environ.get("GRAPE_REPO_404_BREAKER_WINDOW_S", "60"))


_REPO_404_BREAKER_COOLDOWN_S = float(os.environ.get("GRAPE_REPO_404_BREAKER_COOLDOWN_S", "30"))


_REPO_404_STATE_MAX = max(1, int(os.environ.get("GRAPE_REPO_404_STATE_MAX", "4096")))


_repo_404_state: dict = {}


def _ident_of(token) -> str:
    return str(getattr(token, "ident", "") or "")


def _cred_source_of(token) -> str:
    return str(getattr(token, "source", "") or "")


def _repo_404_note(ident: str, upstream_url: str) -> None:
    if not ident:
        return
    now = time.monotonic()
    st = _repo_404_state.setdefault(ident, {"hits": [], "open_until": 0.0})
    st["hits"] = [t for t in st.get("hits", []) if now - t <= _REPO_404_BREAKER_WINDOW_S]
    st["hits"].append(now)
    if len(st["hits"]) >= _REPO_404_BREAKER_THRESHOLD and st.get("open_until", 0.0) <= now:
        st["open_until"] = now + _REPO_404_BREAKER_COOLDOWN_S
        log.warning(
            "repo_identity.project_not_found_alert "
            f"repo={ident} hits={len(st['hits'])} window={_REPO_404_BREAKER_WINDOW_S:.0f}s "
            f"cooldown={_REPO_404_BREAKER_COOLDOWN_S:.0f}s upstream={upstream_url}")
    if len(_repo_404_state) > _REPO_404_STATE_MAX:
        for _k in [k for k, v in _repo_404_state.items()
                   if v.get("open_until", 0.0) <= now]:
            _repo_404_state.pop(_k, None)


def _observe_archived(payload: dict, *, source: str, repo_key: str = "",
                      evidence: str = "") -> None:
    try:
        from src.domains.runtime.engine.repo_archive_watch import observe_repo_archived
        observe_repo_archived(
            repo_key or payload.get("repo") or "",
            source=source, payload=payload, evidence=evidence)
    except Exception as e:
        log.warning(f"repo_archive observe failed source={source} "
                    f"repo={repo_key or payload.get('repo')}: {e}")


def _vcs_url(owner: str, repo: str, subpath: str, params: dict | None = None,
               provider: str = "") -> str:
    mod = _provider_module(provider)
    if mod is None:
        raise ValueError(f"Git provider 未支持: {provider}")
    import urllib.parse
    _seg_fn = getattr(mod, "repo_segment", None)
    if callable(_seg_fn):
        _repo_seg = _seg_fn(_strip_owner_prefix(provider, owner), repo)
    else:
        _o, _r = _quote_owner_repo(owner, repo, provider)
        _repo_seg = f"repos/{_o}/{_r}"
    base = f"{mod.API_BASE}/{_repo_seg}"
    _sub = subpath or ""
    _path_map = dict(getattr(mod, "PATH_MAP", None) or {})
    if _path_map and _sub.startswith("/"):
        _head, _slash, _rest = _sub[1:].partition("/")
        _mapped = _path_map.get("/" + _head)
        if _mapped:
            _sub = str(_mapped) + (("/" + _rest) if _rest else "")
    _rewrite = getattr(mod, "rewrite_path", None)
    if callable(_rewrite):
        try:
            _sub = _rewrite(_sub) or _sub
        except Exception as e:
            log.warning(f"vcs_url rewrite_path failed ({provider}, {_sub}): {e}")
    url = base + "/".join(urllib.parse.quote(seg, safe="") for seg in _sub.split("/"))
    if params:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "", [])})
        if q:
            url += "?" + q
    return url


_UPSTREAM_LOG_WINDOW_DEFAULT = 60.0


_UPSTREAM_LOG_DEDUPER: Any = None


_UPSTREAM_LOG_DEDUPER_LOCK = threading.Lock()


_REPO_PATH_RE = None


def _upstream_log_window_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("GRAPE_UPSTREAM_LOG_WINDOW_SECONDS", "") or
                              _UPSTREAM_LOG_WINDOW_DEFAULT))
    except (TypeError, ValueError):
        return _UPSTREAM_LOG_WINDOW_DEFAULT


def _upstream_deduper():
    global _UPSTREAM_LOG_DEDUPER, _REPO_PATH_RE
    if _UPSTREAM_LOG_DEDUPER is None:
        with _UPSTREAM_LOG_DEDUPER_LOCK:
            if _UPSTREAM_LOG_DEDUPER is None:
                from src.kernel.log_dedupe import WindowDeduper
                _UPSTREAM_LOG_DEDUPER = WindowDeduper(_upstream_log_window_seconds())
                _REPO_PATH_RE = re.compile(r"/repos/([^/]+)/([^/]+)")
    return _UPSTREAM_LOG_DEDUPER


def _upstream_log_key(provider: str, url: str, status_code: Any) -> str:
    global _REPO_PATH_RE
    path = str(url or "").split("?", 1)[0]
    norm = re.sub(r"/\d+(?=/|$)", "/{n}", path)
    if _REPO_PATH_RE is None:
        with _UPSTREAM_LOG_DEDUPER_LOCK:
            if _REPO_PATH_RE is None:
                _REPO_PATH_RE = re.compile(r"/repos/([^/]+)/([^/]+)")
    m = _REPO_PATH_RE.search(norm)
    if m:
        scope = f"{m.group(1)}/{m.group(2)}"
    else:
        scope = norm.split("://")[-1] if "://" in norm else norm
    return f"{provider}:{scope}:{status_code}"


def _is_permanent_upstream_status(status_code: Any) -> bool:
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return False
    return 400 <= code < 500 and code != 429


def _log_upstream_failure(method: str, provider: str, url: str, status_code: Any,
                          detail: Any, kind: str = "upstream error") -> None:
    permanent = _is_permanent_upstream_status(status_code)
    try:
        key = _upstream_log_key(provider, url, status_code)
        decision = _upstream_deduper().note(key)
    except Exception:
        log.warning(f"Git repo API {method} {url} {kind}: {detail}")
        return
    if not decision.emit_full:
        log.debug(f"Git repo API {method} {url} {kind} (deduped folded={decision.folded} key={key})")
        return
    if decision.folded:
        log.warning(
            f"Git repo API upstream error window summary key={key} folded={decision.folded} "
            f"permanent={permanent} window={_upstream_log_window_seconds():.0f}s "
            f"hint=disable subscription or rebind provider")
    hint = ("disable subscription / rebind provider "
            "(POST /api/repos/{owner}/{repo}/vcs-health/reset clears the breaker)"
            if permanent else "")
    log.warning(f"Git repo API {method} {url} {kind}: {detail} "
                f"| permanent={permanent} dedupe_key={key} folded_in_window=0 hint={hint}")


_LABELS_WRITE_CREDENTIAL_HINTS = ("apig token", "ch.00000403", "token has not permission",
                                  "no permission to use token")


_LABELS_WRITE_PERMISSION_HINTS = ("permission", "forbidden", "denied", "not allowed",
                                  "not authorized", "insufficient scope", "权限", "无权")


_LABELS_WRITE_ACTION_HINT = (
    "labels 写（创建标签 / 给 Issue 打标签）需要仓库维护者级权限：请仓库维护者在仓库设置中"
    "创建并授权标签后重试；当前身份一次失败即应转人工，重试或更换 token 均无效"
)


def _is_labels_write(method: str, url: str, body: Any) -> bool:
    path = str(url or "").split("?", 1)[0].rstrip("/")
    _method = str(method or "").upper()
    if _method == "POST" and path.endswith("/labels"):
        return True
    if _method in ("PATCH", "PUT") and re.search(r"/(issues|pulls)/[^/]+$", path):
        if isinstance(body, dict):
            return bool(body.get("labels"))
    return False


def _labels_write_403_error_code(message: str) -> str:
    text = str(message or "").lower()
    if any(hint in text for hint in _LABELS_WRITE_CREDENTIAL_HINTS):
        return "CREDENTIAL_TYPE_UNSUPPORTED"
    if any(hint in text for hint in _LABELS_WRITE_PERMISSION_HINTS):
        return "REPO_WRITE_PERMISSION_REQUIRED"
    return "TOKEN_PERMISSION_INSUFFICIENT"


def _vcs_req(provider: str, method: str, url: str, token: str, body: dict | None = None):
    try:
        _mod = _provider_module(provider)
        if _mod is None:
            raise ValueError(f"Git provider 未支持: {provider}")
        return _mod.request(method, url, token, body)
    except HTTPException:
        raise
    except UpstreamAPIError as e:
        _log_upstream_failure(method, provider, url, e.status_code, str(e))
        if e.status_code == 404 and "project not found" in (e.message or "").lower():
            _repo_404_note(_ident_of(token), url)
        from src.kernel.repo_archive import (build_error_payload, classify as _archive_reason,
                                             FAILURE_LAYER_GIT_REPO_API)
        _arch_reason = _archive_reason(e.status_code, e.message or str(e))
        if _arch_reason:
            _ident = _ident_of(token)
            _pr, _o, _r = ("", "", "")
            try:
                from src.kernel.repo_key import parse_repo_key
                _pr, _o, _r = parse_repo_key(_ident)
            except Exception:
                pass
            _arch_payload = build_error_payload(
                status_code=e.status_code, text=e.message or str(e), headers=e.headers,
                repo=f"{_o}/{_r}" if _o and _r else _ident,
                provider=provider, layer=FAILURE_LAYER_GIT_REPO_API,
                request_id=getattr(e, "request_id", "") or "",
                reason=_arch_reason)
            _observe_archived(_arch_payload, source="git_repo_api",
                              repo_key=_ident, evidence=url)
            raise HTTPException(status_code=e.status_code, detail=_arch_payload)
        if e.status_code == 403 and getattr(e, "retry_uncertain", False) and method != "GET":
            from src.kernel.config import request_id_var
            _rid = request_id_var.get()
            log.warning(f"git-repo write fallback uncertain: {method} {url.split('?', 1)[0]} "
                        f"retry_error={getattr(e, 'retry_error', '')} "
                        f"retry_status={getattr(e, 'retry_status', 0)}")
            _u_ident = _ident_of(token)
            _u_source = _cred_source_of(token)
            _u_detail = {
                "code": 504,
                "uncertain": True,
                "request_id": _rid,
                "fallback_retried": True,
                "fallback_retry_status": getattr(e, "retry_status", 0) or 0,
                "message": "写请求已用同一用户的备用凭据重试，落地状态不确定：先回读核对"
                           "（如 issues comments list），已落地禁止重试；确认未落地才可用新键或原键重试",
            }
            if _u_ident and _u_source in ("user", "bot"):
                try:
                    from src.domains.runtime.vcs.token_error import platform_display_name
                    from src.kernel.account_security import upstream_excerpt as _excerpt_of
                    _u_fields = auth_failure_fields(
                        403, e.message or "",
                        provider_name=platform_display_name(provider),
                        credential_source=_u_source)
                    _u_detail.update({
                        "credential_source": _u_source,
                        "credential_used": "oauth",
                        "provider": provider,
                        "repo_key": _u_ident,
                        "upstream_excerpt": _excerpt_of(e.message or ""),
                        "fallback_recovery": _u_fields.get("recovery") or "",
                    })
                except Exception as _ue:
                    log.debug(f"write fallback uncertain attribution skipped: {_ue}")
            raise HTTPException(status_code=504, detail=_u_detail)
        msg = e.message or f"{provider} API 上游错误 ({e.status_code})"
        if e.status_code == 404:
            _hint = _repo_case_mismatch_hint()
            if _hint:
                msg = f"{msg}；{_hint}"
        _detail = {"code": e.status_code, "message": msg}
        _cred_ident = _ident_of(token)
        _cred_source = _cred_source_of(token)
        if e.status_code == 401 and _cred_source == "user":
            from src.domains.runtime.vcs.token_error import user_token_invalid_msg
            _detail.update({
                "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
                "credential_source": "user",
                "provider": provider,
                "message": user_token_invalid_msg(provider),
            })
        elif e.status_code == 401 and _cred_ident and _cred_source != "user":
            from src.kernel.credential_errors import (
                CredentialErrorCode, credential_error_detail)
            _endpoint = str(url or "").split("?", 1)[0]
            _rc_detail = credential_error_detail(
                CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value,
                provider, repo_key=_cred_ident, endpoint=_endpoint)
            _detail.update({
                "error_code": CredentialErrorCode.CREDENTIAL_TOKEN_REJECTED_UPSTREAM.value,
                "credential_source": "bot",
                "repo_key": _cred_ident,
                "provider": provider,
                "endpoint": _endpoint,
                "message": _rc_detail["message"],
            })
        elif e.status_code == 403 and _cred_ident and _cred_source in ("user", "bot"):
            from src.kernel.account_security import upstream_excerpt as _excerpt_of
            _endpoint = str(url or "").split("?", 1)[0]
            _detail.update({
                "error_code": "TOKEN_PERMISSION_INSUFFICIENT",
                "credential_source": _cred_source,
                "provider": provider,
                "repo_key": _cred_ident,
                "endpoint": _endpoint,
                "upstream_excerpt": _excerpt_of(e.message or ""),
            })
        elif e.status_code in (401, 403):
            _detail["error_code"] = "TOKEN_PERMISSION_INSUFFICIENT"
        _security_blocked = False
        try:
            from src.kernel.account_security import (
                is_account_security_blocked, build_error_detail)
            from src.domains.runtime.vcs.token_error import platform_display_name
            if is_account_security_blocked(e.status_code, msg):
                _asb = build_error_detail(
                    e.status_code, msg,
                    provider_label=platform_display_name(provider))
                _detail.update({
                    "error_code": _asb["error_code"],
                    "retryable": _asb["retryable"],
                    "message": _asb["message"],
                    "action": _asb["action"],
                    "account": _asb["account"],
                    "upstream_excerpt": _asb["upstream_excerpt"],
                })
                _security_blocked = True
        except Exception as _ase:
            log.debug(f"_vcs_req: account security classify skipped: {_ase}")
        if _detail.get("error_code") == "TOKEN_PERMISSION_INSUFFICIENT":
            _error_code = "TOKEN_PERMISSION_INSUFFICIENT"
            if e.status_code == 403 and _is_labels_write(method, url, body):
                _error_code = _labels_write_403_error_code(e.message or "")
                if _error_code == "REPO_WRITE_PERMISSION_REQUIRED":
                    _detail["message"] = f"{msg}；{_LABELS_WRITE_ACTION_HINT}"
            _detail["error_code"] = _error_code
        if e.status_code in (401, 403) and not _security_blocked:
            from src.domains.runtime.vcs.token_error import platform_display_name
            _auth_fields = auth_failure_fields(
                e.status_code, e.message or str(e),
                provider_name=platform_display_name(provider),
                credential_source=_cred_source)
            _detail.update(_auth_fields)
            if e.status_code == 401 and _cred_source == "user":
                _detail["recovery"] = _detail.get("message") or ""
            else:
                _detail["message"] = attribute_message(
                    _detail.get("message") or msg, _auth_fields)
        raise HTTPException(status_code=e.status_code, detail=_detail)
    except UpstreamTimeoutError as e:
        _log_upstream_failure(method, provider, url, 504, str(e), kind="upstream timeout")
        if method != "GET":
            from src.kernel.config import request_id_var
            rid = request_id_var.get()
            raise HTTPException(status_code=504, detail={
                "code": 504,
                "uncertain": True,
                "request_id": rid,
                "message": "写请求上游超时，落地状态不确定：先回读核对（如 issues comments list），"
                           "已落地禁止重试；确认未落地才可用新键或原键重试",
            })
        raise HTTPException(status_code=502, detail={"code": 502,
                                                     "message": f"{provider} API 调用失败: {str(e)[:120]}"})
    except Exception as e:
        log.warning(f"Git repo API {method} {url} failed: {e}")
        raise HTTPException(status_code=502, detail={"code": 502, "message": f"{provider} API 调用失败: {str(e)[:120]}"})


def _pull_head_value(detail: dict) -> "tuple[str, str]":
    head = detail.get("head")
    if isinstance(head, dict):
        ref = str(head.get("ref") or head.get("label") or head.get("branch") or "").strip()
        sha = str(head.get("sha") or "").strip()
        return ref, sha
    ref = str(detail.get("head_ref") or detail.get("source_branch")
              or detail.get("head_branch") or "").strip()
    sha = str(detail.get("head_sha") or detail.get("sha") or "").strip()
    return ref, sha


def _pull_head_repo(detail: dict, owner: str, repo: str) -> "tuple[str, str]":
    head = detail.get("head")
    if not isinstance(head, dict):
        return owner, repo
    head_repo = head.get("repo")
    if not isinstance(head_repo, dict):
        return owner, repo
    candidates = [
        head_repo.get("full_name"),
        head_repo.get("path_with_namespace"),
    ]
    namespace = head_repo.get("namespace")
    ns_path = ""
    if isinstance(namespace, dict):
        ns_path = str(namespace.get("full_path") or namespace.get("path") or "").strip()
    elif isinstance(namespace, str):
        ns_path = namespace.strip()
    name = str(head_repo.get("path") or head_repo.get("name") or "").strip()
    if ns_path and name:
        candidates.append(f"{ns_path}/{name}")
    owner_obj = head_repo.get("owner")
    if isinstance(owner_obj, dict) and name:
        owner_login = str(owner_obj.get("login") or owner_obj.get("username")
                          or owner_obj.get("path") or "").strip()
        if owner_login:
            candidates.append(f"{owner_login}/{name}")
    for raw in candidates:
        full = str(raw or "").strip().strip("/")
        if not full or "/" not in full:
            continue
        head_owner, head_name = full.rsplit("/", 1)
        head_owner, head_name = head_owner.strip(), head_name.strip()
        if head_owner and head_name:
            return head_owner, head_name
    return owner, repo


def _branch_tip_single(owner: str, repo: str, ref: str, token: str, p: str, repo_key: str):
    import urllib.parse as _up
    _url = _vcs_url(owner, repo, "/branches", None, p) + "/" + _up.quote(str(ref), safe="")
    try:
        branch = _vcs_req(p, "GET", _url, token)
    except HTTPException as e:
        if e.status_code == 404:
            log.debug(f"branch tip single 404 {owner}/{repo}@{ref} provider={p}")
        else:
            log.warning(f"branch tip single lookup failed {owner}/{repo}@{ref} "
                        f"provider={p} status={e.status_code}")
        return None
    except Exception as e:
        log.warning(f"branch tip single lookup degraded {owner}/{repo}@{ref} "
                    f"provider={p}: {e!r}")
        return None
    if not isinstance(branch, dict):
        return None
    commit = branch.get("commit") if isinstance(branch.get("commit"), dict) else {}
    sha = str(commit.get("sha") or commit.get("id") or branch.get("sha") or "").strip()
    if not sha:
        return None
    _remember_branch_tip(repo_key, ref, sha)
    return {"exists": True, "sha": sha, "source": "branch"}


def _provider_branch_tip(owner: str, repo: str, ref: str, token: str, p: str,
                         use_cache: bool = True):
    ref = str(ref or "").strip()
    if not ref:
        return None
    _rk = f"{p}:{owner}/{repo}"
    if use_cache:
        try:
            from src.domains.runtime.vcs.pr_resync import cached_branch_tip, push_tip
            pushed = push_tip(_rk, ref)
        except Exception:
            pushed = ""
        if pushed:
            return {"exists": True, "sha": pushed, "source": "push"}
        try:
            from src.domains.runtime.vcs.pr_resync import (
                SNAPSHOT_TIP_SOURCE, cached_branch_tip)
            cached = cached_branch_tip(_rk, ref)
        except Exception:
            cached = ""
        if cached:
            return {"exists": True, "sha": cached, "source": SNAPSHOT_TIP_SOURCE}
    _one = _branch_tip_single(owner, repo, ref, token, p, _rk)
    if _one is not None:
        return _one
    try:
        branches = _vcs_req(p, "GET",
                            _vcs_url(owner, repo, "/branches", {"per_page": 100}, p), token)
    except HTTPException as e:
        if e.status_code == 404:
            return {"exists": False, "sha": "", "source": "branches"}
        return None
    except Exception as e:
        log.warning(f"branch tip lookup degraded {owner}/{repo}@{ref}: {e!r}")
        return None
    if isinstance(branches, list):
        for b in branches:
            if not isinstance(b, dict):
                continue
            if str(b.get("name") or "").strip() != ref:
                continue
            commit = b.get("commit") if isinstance(b.get("commit"), dict) else {}
            sha = str(commit.get("sha") or commit.get("id") or b.get("sha") or "").strip()
            _remember_branch_tip(_rk, ref, sha)
            return {"exists": True, "sha": sha, "source": "branches"}
        try:
            commits = _vcs_req(p, "GET",
                               _vcs_url(owner, repo, "/commits",
                                        {"sha": ref, "per_page": 1}, p), token)
        except HTTPException as e:
            if e.status_code == 404 and p in ("gitcode", "github"):
                return {"exists": False, "sha": "", "source": "commits"}
            log.warning(f"pr_resync: branch tip commits fallback failed "
                        f"owner={owner} repo={repo} ref={ref} provider={p} "
                        f"status={e.status_code}")
            return None
        except Exception as e:
            log.warning(f"pr_resync: branch tip commits fallback error "
                        f"owner={owner} repo={repo} ref={ref} provider={p} "
                        f"{e!r}")
            return None
        if isinstance(commits, list) and commits and isinstance(commits[0], dict):
            sha = str(commits[0].get("sha") or commits[0].get("id") or "").strip()
            if sha:
                _remember_branch_tip(_rk, ref, sha)
                return {"exists": True, "sha": sha, "source": "commits"}
    return None


def _authoritative_branch_tip(owner: str, repo: str, ref: str,
                              token: str, p: str):
    from src.domains.runtime.vcs.pr_resync import SNAPSHOT_TIP_SOURCE
    tip = _provider_branch_tip(owner, repo, ref, token, p)
    if isinstance(tip, dict) and tip.get("source") == SNAPSHOT_TIP_SOURCE:
        live = _provider_branch_tip(owner, repo, ref, token, p, use_cache=False)
        if live is not None:
            return live
    return tip


def _remember_branch_tip(repo_key: str, ref: str, sha: str) -> None:
    try:
        from src.domains.runtime.vcs.pr_resync import remember_branch_tip
        remember_branch_tip(repo_key, ref, sha)
    except Exception as _e:
        log.debug(f"pr_resync: cache branch tip skipped: {_e}")


def resolve_live_pr_head_tip(repo_key: str, pr_number, token: str = "") -> dict:
    out = {"sha": "", "ref": "", "source": ""}
    try:
        from src.kernel.repo_key import parse_repo_key
        p, owner, repo = parse_repo_key(repo_key)
    except Exception as _e:
        log.warning(f"pr_resync: live head tip parse repo_key failed {repo_key}: {_e}")
        return out
    try:
        n = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        return out
    if n <= 0:
        return out
    _token = token
    if not _token:
        try:
            from src.domains.mgmt.public import get_gitcode_token
            _token = get_gitcode_token(repo_key=repo_key) or ""
        except Exception:
            _token = ""
    try:
        detail = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{n}", None, p), _token)
    except Exception as _e:
        log.warning(f"pr_resync: live head tip pull detail failed {repo_key}#{n}: {_e}")
        return out
    if not isinstance(detail, dict):
        return out
    head_ref, _recorded_sha = _pull_head_value(detail)
    if not head_ref:
        return out
    head_owner, head_name = _pull_head_repo(detail, owner, repo)
    tip = _authoritative_branch_tip(head_owner, head_name, head_ref, _token, p)
    if not isinstance(tip, dict) or not tip.get("exists"):
        return out
    return {"sha": str(tip.get("sha") or "").strip(), "ref": head_ref,
            "source": str(tip.get("source") or "")}


_PULL_FILES_PAGE_SIZE = 100


_PULL_FILES_MAX_PAGES = 20


def _pull_stat_is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _pull_files_hook(provider: str):
    mod = _provider_module(provider)
    hook = getattr(mod, "normalize_pull_files", None) if mod is not None else None
    return hook if callable(hook) else None


def _pull_files_payload(resp, provider: str):
    hook = _pull_files_hook(provider)
    if hook is not None:
        try:
            resp = hook(resp)
        except Exception as e:
            log.warning(f"pulls files: provider normalize hook failed ({provider}): {e}")
            return None, {}, False
    if isinstance(resp, list):
        return [item for item in resp if isinstance(item, dict)], {}, False
    if not isinstance(resp, dict):
        log.warning(f"pulls files: unexpected upstream shape {type(resp).__name__}; treated as unknown")
        return None, {}, False
    pagination = resp.get("_pagination")
    pagination = dict(pagination) if isinstance(pagination, dict) else {}
    raw = resp.get("files")
    if not isinstance(raw, list):
        log.warning(f"pulls files: upstream dict without a files list "
                    f"(keys={sorted(str(k) for k in resp)[:8]}); treated as unknown")
        return None, {}, False
    files = [item for item in raw if isinstance(item, dict)]
    return files, pagination, resp.get("truncated") is True


def _pull_files_fetch_all(owner: str, repo: str, number: int | str, p: str, token: str):
    files: list = []
    seen: set = set()
    hint = None
    complete = False
    for page in range(1, _PULL_FILES_MAX_PAGES + 1):
        resp = _vcs_req(p, "GET", _vcs_url(owner, repo, f"/pulls/{number}/files",
                                           {"page": page, "per_page": _PULL_FILES_PAGE_SIZE}, p),
                        token)
        batch, pagination, truncated = _pull_files_payload(resp, provider=p)
        if batch is None:
            break
        if truncated:
            break
        batch = _normalize_pull_files_diff(batch, warn=False)
        batch = _project_pull_files_status(batch)
        if hint is None and _pull_stat_is_int(pagination.get("changed_files")):
            hint = pagination["changed_files"]
        added = 0
        for item in batch:
            key = (item.get("filename") or json.dumps(item, sort_keys=True, default=str))
            if key in seen:
                continue
            seen.add(key)
            files.append(item)
            added += 1
        if hint is not None and len(files) >= hint:
            complete = True
            break
        if added == 0 or len(batch) != _PULL_FILES_PAGE_SIZE:
            if len(batch) > _PULL_FILES_PAGE_SIZE:
                log.debug(f"pulls files: upstream ignores pagination "
                          f"({owner}/{repo}#{number} page={page} got {len(batch)} "
                          f"> per_page={_PULL_FILES_PAGE_SIZE}); treating as full set")
            complete = hint is None or len(files) >= hint
            break
    return files, hint, complete


def _normalize_pull_files_diff(resp, warn: bool = True):
    if not isinstance(resp, list):
        return resp
    for item in resp:
        if not isinstance(item, dict):
            continue
        top_diff = item.get("diff")
        patch = item.get("patch")
        if isinstance(top_diff, str) and top_diff:
            if not isinstance(patch, dict) or not patch.get("diff"):
                merged = dict(patch) if isinstance(patch, dict) else {}
                merged["diff"] = top_diff
                item["patch"] = merged
            item.pop("diff", None)
        elif isinstance(patch, str) and patch:
            diff_text = patch
            try:
                decoded = json.loads(patch)
            except (ValueError, TypeError):
                decoded = None
            if isinstance(decoded, dict) and isinstance(decoded.get("diff"), str) \
                    and decoded["diff"]:
                diff_text = decoded["diff"]
            item["patch"] = {"diff": diff_text}
        final = item.get("patch")
        if not isinstance(final, dict) or not final.get("diff"):
            if warn:
                log.warning(f"Pull files diff consistency check failed for {item.get('filename')!r}: "
                            "no non-empty diff at .patch.diff after normalization")
    return resp


_PULL_FILE_STATUS_ALIASES = {
    "added": "added", "created": "added", "new": "added", "add": "added", "a": "added",
    "modified": "modified", "changed": "modified", "updated": "modified",
    "edit": "modified", "modify": "modified", "m": "modified",
    "removed": "removed", "deleted": "removed", "delete": "removed", "d": "removed",
    "renamed": "renamed", "rename": "renamed", "r": "renamed",
    "unchanged": "unchanged", "copied": "copied", "copy": "copied",
}


_PULL_FILE_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", re.M)


_PULL_FILE_ADD_HEADER_RE = re.compile(r"^(?:new file mode|--- /dev/null$)", re.M)


_PULL_FILE_REMOVE_HEADER_RE = re.compile(r"^(?:deleted file mode|\+\+\+ /dev/null$)", re.M)


_PULL_FILE_RENAME_HEADER_RE = re.compile(r"^(?:rename from|rename to)\b", re.M)


def _canonical_pull_file_status(value):
    if not isinstance(value, str):
        return None
    return _PULL_FILE_STATUS_ALIASES.get(value.strip().lower())


_PULL_FILE_PATCH_FLAG_KEYS = ("new_file", "deleted_file", "renamed_file")


def _pull_file_status_from_flags(*sources):
    for flag, status in (("renamed_file", "renamed"), ("new_file", "added"), ("deleted_file", "removed")):
        if any(isinstance(source, dict) and source.get(flag) is True for source in sources):
            return status
    return None


def _pull_file_has_flags(*sources) -> bool:
    return any(isinstance(source, dict) and
               any(key in source for key in _PULL_FILE_PATCH_FLAG_KEYS)
               for source in sources)


def _pull_diff_header(diff: str) -> str | None:
    head = _PULL_FILE_HUNK_RE.search(diff)
    return diff[:head.start()] if head else diff


def _pull_file_is_renamed(item: dict, diff: str) -> bool:
    if item.get("renamed_file") is True:
        return True
    old = item.get("previous_filename") or item.get("old_path") or item.get("old_filename")
    new = item.get("filename") or item.get("new_path") or ""
    if old and old != new:
        return True
    header = _pull_diff_header(diff)
    return bool(header and _PULL_FILE_RENAME_HEADER_RE.search(header))


def _pull_file_status_from_diff(diff: str) -> str | None:
    header = _pull_diff_header(diff) or ""
    if _PULL_FILE_ADD_HEADER_RE.search(header):
        return "added"
    if _PULL_FILE_REMOVE_HEADER_RE.search(header):
        return "removed"
    head = _PULL_FILE_HUNK_RE.search(diff)
    if head:
        old_start, new_start = int(head.group(1)), int(head.group(2))
        if new_start == 0 and old_start > 0:
            return "removed"
    return "modified"


def _project_pull_files_status(resp):
    for item in _iter_pull_file_dicts(resp):
        patch = item.get("patch")
        diff = item.get("diff")
        if not isinstance(diff, str) or not diff:
            diff = patch.get("diff") if isinstance(patch, dict) else ""
        if not isinstance(diff, str):
            diff = ""

        flagged = _pull_file_status_from_flags(item, patch)
        if flagged:
            item["status"] = flagged
            continue

        explicit = _canonical_pull_file_status(item.get("status"))
        if explicit:
            item["status"] = explicit
            continue

        if _pull_file_is_renamed(item, diff):
            item["status"] = "renamed"
            continue

        if _pull_file_has_flags(item, patch):
            item["status"] = "modified"
            continue

        inferred = _pull_file_status_from_diff(diff) if diff else None
        if inferred:
            item["status"] = inferred
            continue
        item["status"] = "modified"
    return resp


def _iter_pull_file_dicts(resp):
    if isinstance(resp, list):
        for item in resp:
            if isinstance(item, dict):
                yield item
