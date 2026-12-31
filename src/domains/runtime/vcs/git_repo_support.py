"""Runtime VCS transport helpers extracted from src/api/git_repo_api (Issue #7748)."""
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
    """provider → 模块消费面（代码模块优先；纯配卡平台走通用垫片；无则 None）。

    统一入口：URL/凭据/契约开关消费全部经此取模块，避免逐处 `_PROVIDER_MODULES[p]`
    KeyError 或平台名字面量分支（台阶3：卡驱动平台与代码模块同消费面）。
    """
    mod = _PROVIDER_MODULES.get(provider)
    if mod is not None:
        return mod
    try:
        from src.domains.runtime.vcs.providers import module_for
        return module_for(provider)
    except Exception:
        return None


def _strip_owner_prefix(provider: str, owner: str) -> str:
    """剥离 owner 的 `provider:` 前缀（repo_key 派生面与裸 owner 等价，Issue #466）。"""
    _owner = str(owner or "")
    _prefix = f"{provider}:"
    if _prefix and _owner.startswith(_prefix):
        return _owner[len(_prefix):]
    return _owner


def _repo_key_for(provider: str, owner: str, repo: str) -> str:
    """由 (provider, owner, repo) 派生 repo_key；owner 的 `provider:` 前缀先剥离。

    Issue #5403：``to_repo_key`` 见冒号即原样返回（``src/kernel/repo_key.py``），
    因此带前缀的 owner 直接拼装会得到 ``gitcode:gitcode:o/r``——与会话仓/台账键
    不等（``canonical_repo_key`` 不折叠嵌套前缀）。同源消费方：会话仓 scope/capability
    校验、bot 凭据查询与审计键、出站台账的 PR 归属（自合闸门）。前缀输入必须与裸
    owner 落到同一个键。
    """
    from src.kernel.repo_key import to_repo_key
    _bare = _strip_owner_prefix(provider, owner)
    if provider:
        return to_repo_key(f"{provider}:{_bare}/{repo}")
    return to_repo_key(f"{_bare}/{repo}")


def _quote_owner_repo(owner: str, repo: str, provider: str) -> tuple[str, str]:
    """owner/repo 去前缀 + 逐段 percent-encode。"""
    import urllib.parse
    return (urllib.parse.quote(_strip_owner_prefix(provider, owner), safe=""),
            urllib.parse.quote(str(repo or ""), safe=""))


_REPO_PATH_CTX: "_contextvars.ContextVar[tuple]" = _contextvars.ContextVar(
    "git_repo_path", default=())


def _repo_case_mismatch_hint() -> str:
    """上游 404 时给出大小写诊断（命中仓登记但写法不同才返回，否则空串）。"""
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
    """从 token 取仓库身份（非 ``_IdentToken`` / 已转普通 str 时返回空串，宁可无归属）。"""
    return str(getattr(token, "ident", "") or "")


def _cred_source_of(token) -> str:
    """从 token 取凭据来源（``"bot"`` / ``"user"``；非 ``_IdentToken`` 返回空串）。

    401 文案的判据是「凭据属于谁」，不是「token 有没有仓库归属」——两者在
    ``USER_SCOPE``／接管分支会同时为真（用户本人凭据也带仓库归属）。
    """
    return str(getattr(token, "source", "") or "")


def _repo_404_note(ident: str, upstream_url: str) -> None:
    """记录一次 GitCode「Project not found」404；窗口内达阈值即短熔断并告警（Issue #4087）。"""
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
    """Issue #6045：把归档识别结果交给调度侧观测点（告警 + 运行中任务留证）。

    观测失败不得改变上游错误语义（best-effort，仅告警不抛）。
    """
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
    """拼 provider 原生 URL。无默认 provider（空串）→ fail-fast，不静默 gitcode。

    三类模块钩子消费（无钩子=github 缺省契约，行为零变更）：
    - `repo_segment(owner, repo)`：仓库资源段（gitlab=/projects/{owner}%2Frepo；
      卡驱动=卡内模板；无钩子=/repos/{owner}/{repo}）；
    - `PATH_MAP`：网关子路径首段 → 原生资源段（gitlab /pulls→/merge_requests）；
    - owner 可带 `provider:` 前缀（repo_key 派生面），拼 URL 前剥离。
    """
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
    """惰性构造窗口去重器（window 可配，便于线上调参与测试）。"""
    global _UPSTREAM_LOG_DEDUPER, _REPO_PATH_RE
    if _UPSTREAM_LOG_DEDUPER is None:
        with _UPSTREAM_LOG_DEDUPER_LOCK:
            if _UPSTREAM_LOG_DEDUPER is None:
                from src.kernel.log_dedupe import WindowDeduper
                _UPSTREAM_LOG_DEDUPER = WindowDeduper(_upstream_log_window_seconds())
                _REPO_PATH_RE = re.compile(r"/repos/([^/]+)/([^/]+)")
    return _UPSTREAM_LOG_DEDUPER


def _upstream_log_key(provider: str, url: str, status_code: Any) -> str:
    """日志去重 key：provider + 仓库 + 归一资源（数字段→{n}）+ 错误码。"""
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
    """Issue #3759：4xx 除 429 视为永久失败（429 限流属可重试）。"""
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return False
    return 400 <= code < 500 and code != 429


def _log_upstream_failure(method: str, provider: str, url: str, status_code: Any,
                          detail: Any, kind: str = "upstream error") -> None:
    """上游失败日志（窗口聚合 + 永久失败处置建议）。

    - 窗口内首条：完整上游 URL/响应体（排障需要）+ `permanent`/`hint` 结构字段；
    - 窗口内后续：只计数（debug），不再刷 WARNING；
    - 窗口滚动：先补一条上一窗口的汇总（`folded=N`），再输出新首条。
    """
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
    """是否 labels 写路径（单点判据：method + path + body，供 `_vcs_req` 归因）。

    - `POST .../labels`（GitHub/GitCode/GitLab 同形态）→ labels 创建；
    - `PATCH .../issues/{n}` 且 payload 的 `labels` 非空 → Issue 打标签；
    - `PATCH/PUT .../pulls/{n}` 且 payload 的 `labels` 非空 → PR 打标签。
      PR 标签通道按平台二分：GitHub 走 `PATCH /issues/{n}`（`pr_labels_via_issues`），
      GitCode/Gitee/GitLab 直接进 `PATCH /pulls/{n}` body（见 `update_pull`）——两条
      通道都要覆盖，否则这些平台的 PR 标签写 403 仍回落 `TOKEN_PERMISSION_INSUFFICIENT`。
      空 labels 被翻译层丢弃（`apply_rules` 跳过空值），故「body 有非空 labels」等价于
      「本次确实在写 labels」；纯 body/title/state/assignee/milestone_id 的 PATCH 不会被误分类。
    """
    path = str(url or "").split("?", 1)[0].rstrip("/")
    _method = str(method or "").upper()
    if _method == "POST" and path.endswith("/labels"):
        return True
    if _method in ("PATCH", "PUT") and re.search(r"/(issues|pulls)/[^/]+$", path):
        if isinstance(body, dict):
            return bool(body.get("labels"))
    return False


def _labels_write_403_error_code(message: str) -> str:
    """labels 写 403 的原因码二分（未命中任何一类 → 回落既有 `TOKEN_PERMISSION_INSUFFICIENT`）。"""
    text = str(message or "").lower()
    if any(hint in text for hint in _LABELS_WRITE_CREDENTIAL_HINTS):
        return "CREDENTIAL_TYPE_UNSUPPORTED"
    if any(hint in text for hint in _LABELS_WRITE_PERMISSION_HINTS):
        return "REPO_WRITE_PERMISSION_REQUIRED"
    return "TOKEN_PERMISSION_INSUFFICIENT"


def _vcs_req(provider: str, method: str, url: str, token: str, body: dict | None = None,
             timeout: "float | None" = None):
    """按 provider 注册表分发原生 API 调用（新增 provider=加模块）。

    Issue #549/#558：上游 Git 平台返回 >=400 时透传真实状态码与完整 message
    （404 → 404，403 → 403…，不截断），502 仅保留给代理自身故障（连接失败/超时/非上游异常）。

    Issue #3759：上游失败日志按「仓库 + 资源 + 错误码」窗口聚合（默认 60s）。孤儿仓库卡
    （上游已删）此前每小时打 76 条同样 404 WARNING，每条带完整响应体，永不收敛；现在
    窗口内只留首条完整响应 + 计数，并在 message 里写明处置建议。永久失败（4xx 除 429）
    由 `issue_poll_breaker` 在仓储读路径上落仓库级熔断台账，本函数只负责分类与降噪，
    不改对外 HTTP 状态码语义（#549/#558 契约保持）。
    """
    try:
        _mod = _provider_module(provider)
        if _mod is None:
            raise ValueError(f"Git provider 未支持: {provider}")
        if timeout is None:
            return _mod.request(method, url, token, body)
        return _mod.request(method, url, token, body, timeout=timeout)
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
    """从 provider PR 详情取 (head_ref, head_sha)，兼容多平台字段形态。"""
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
    """解析 PR head 分支所属仓库的 (owner, repo)；缺失时回落 base 仓（同仓 PR）。

    跨 fork PR 的 head 分支名常与 base 仓某个分支同名（``dev`` → ``dev`` 这种是常态）。
    拿 base 仓解析 head 分支 tip 命中的是 base 仓那条同名分支，会把 recorded head.sha
    改写成 base tip（``head_stale_reason=head_sha_mismatch``），pulls files 也随之走
    base...base 的 compare 变成 0 变更——审查侧一致性锚点随即判「被审 head 与现场不一致」
    而拒绝出结论。head tip 必须在 PR 自己的 head 仓解析，只有 provider 没给 head 仓信息
    或 head 仓就是 base 仓（同仓 PR）时才回落 base。
    """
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
    """按分支名精确取 tip（`/branches/{ref}`），返回 dict 或 None。

    整份 branches 列表（`?per_page=100`）在分支多的仓是秒级（GitCode 实测 2.1~3.0s），
    而这里只问一个名字（同条件实测 ~0.5s）。任何无法判定——404、异常、返回形态不认识
    ——都返回 None，由上层走原「列表 + commits」路径，fail-open 语义不变。
    """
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
    """解析远端 head 分支 tip，返回 ``{"exists", "sha", "source"}``；无法判定返回 None。

    Issue #5204：优先采用 push 事件记录的权威 tip（provider 分支查询可能滞后于
    push 投递），其次按分支名精确查（`/branches/{ref}`），再其次查 branches 列表，
    最后按 commits?sha 兜底。fail-open：任何查询失败/不确定都返回 None，不误标 stale。

    Issue #7255：``source`` 区分「权威 tip」（push/实时查询）与「缓存快照」（cache）。
    push 事件记录的是被投递的新 tip，可视为权威；读侧 ``cached_branch_tip`` 只是上
    一次读取的快照，可能落后分支，故单独标 ``cache``，由调用方以
    ``provider_snapshot_stale`` 语义处理而不是冒充远端 tip。
    ``use_cache=False`` 跳过缓存直接查实时分支（调用方在缓存与记录 head 冲突时用它确认）。
    """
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
    """分支 tip 解析并强制回源实时值（Issue #5204/#7255：缓存快照不权威）。"""
    from src.domains.runtime.vcs.pr_resync import SNAPSHOT_TIP_SOURCE
    tip = _provider_branch_tip(owner, repo, ref, token, p)
    if isinstance(tip, dict) and tip.get("source") == SNAPSHOT_TIP_SOURCE:
        live = _provider_branch_tip(owner, repo, ref, token, p, use_cache=False)
        if live is not None:
            return live
    return tip


def _remember_branch_tip(repo_key: str, ref: str, sha: str) -> None:
    """写读侧分支 tip 缓存（失败静默，不影响主路径）。"""
    try:
        from src.domains.runtime.vcs.pr_resync import remember_branch_tip
        remember_branch_tip(repo_key, ref, sha)
    except Exception as _e:
        log.debug(f"pr_resync: cache branch tip skipped: {_e}")


def resolve_live_pr_head_tip(repo_key: str, pr_number, token: str = "") -> dict:
    """按分支真实 tip 解析 PR head（Issue #7255 二次取号，与 pulls get 同口径）。

    provider 的 PR 详情可能滞后于分支（#5204 场景：同名分支重建/force-push），不能
    直接当作审查锚点。这里复用 ``_provider_branch_tip`` 的权威优先级——push 记录优先，
    缓存快照强制回源实时分支，实时不可得才保留缓存。返回 ``{"sha","ref","source"}``；
    分支 tip 无法解析时 ``sha`` 为空，由调用方 fail-open 保持原锚点。
    """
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
    """统计字段有效值判定：只认 int（bool 是 int 子类，必须排除）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _pull_files_hook(provider: str):
    """provider「PR 变更文件列表」响应归一钩子（无钩子 → ``None``，上游原样进形态识别）。

    与仓库树/文件内容的 ``tree_url``/``normalize_*`` 钩子同形态：方言（字段名、单次全量/
    截断语义）由 provider 模块收口，路由层只做平台无关的形态识别。内置 gitlab 与自建
    GitLab 方言卡都经 ``_provider_module`` 拿到同一钩子（自建卡是族模块代理）。
    """
    mod = _provider_module(provider)
    hook = getattr(mod, "normalize_pull_files", None) if mod is not None else None
    return hook if callable(hook) else None


def _pull_files_payload(resp, provider: str):
    """从上游响应提取 ``(files, pagination, truncated)``；形态不可识别返回 ``(None, {}, False)``。

    先过 provider 归一钩子（如 GitLab 把 ``/merge_requests/{iid}/changes`` 响应归一成
    ``{files: [...], _pagination: {...}}``，Issue #6032），再做**平台无关**的形态识别：
    顶层数组 / ``{files: [], _pagination: {...}}``。其余形态（错误回显 ``{"ok": true}``、
    ``{files: null}``、字符串等）一律视为**未知**：调用方必须显式 null，禁止退化成
    「0 变更」（Issue #6022 QA Required-1）。

    ``truncated=True`` 表示上游自报**变更集本身被截断**（钩子以中性 ``truncated`` 标出）：
    条数既不是总数，逐文件汇总也不完整 → 两侧都不得据此出数（QA 建议项 3）。
    """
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
    """分页拉取 PR 变更文件全量，返回 ``(files, changed_files_hint, complete)``。

    ``complete=True`` 仅表示「逐文件条数与上游总数不矛盾，汇总可信」：
    - 拿到上游总数并已收满 → complete；
    - 上游无总数且出现短页/超长页（数据流结束、或上游根本没在分页）→ complete；
    - 本页无新增条目（上游对任何 page 返回同一份数据）→ 数据流结束，complete；
    - 上游总数大于实际条数（短页口径不符）、页数封顶仍满页、或上游形态不可识别
      → ``complete=False``（无总数可用时统计不可信，调用方须显式 null）。

    ⚠️ 结束条件必须同时覆盖「上游忽略分页参数」：GitCode v5 的 ``/pulls/{n}/files``
    实测无论 ``page``/``per_page`` 传什么都返回同一份全量数组（205 文件 PR 亦然）。
    只按 ``len(batch) < per_page`` 收尾会让这类上游被翻满 20 页、每页重下一份全量
    （205 文件 ≈ 1.38MB × 20 ≈ 27MB），且 final ``complete=False`` 把统计打成 null。

    出口即落地 ``.patch.diff`` 契约（与路由侧同一归一键，``warn=False``）：merge gate /
    files_enrich 等非路由消费方读的是 ``patch.diff``，GitLab 的 ``/changes`` 方言把
    diff 放在**顶层** ``.diff``，不在此收敛则闸门冲突扫描恒空（Issue #6031 QA）。
    """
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
    """Issue #731: normalize pull files diff field path to unified ``.patch.diff``.

    GitCode may return file objects with a top-level ``.diff`` string (mixed structure
    seen from the platform API). Move it into ``.patch = {"diff": ...}`` (merging with
    existing patch metadata) and drop the top-level key. Also convert legacy
    string-valued ``.patch`` into the object form. Consistency assertion afterwards:
    every file object with diff content must expose it at ``.patch.diff``; abnormal
    structures are logged via log.warning instead of being silently passed through.

    Issue #750: string-valued ``.patch`` may be a doubly JSON-encoded payload
    (``"{\\"diff\\": ...}"``). Try an inner ``json.loads`` first: if it decodes into a
    dict with a ``diff`` key, that value is the bare diff text; otherwise treat the
    string itself as a raw diff. ``.patch.diff`` is therefore always a bare diff text
    string, so a single ``json.loads`` of the CLI output suffices downstream.
    """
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
    """显式 status 归一为规范枚举；未知/缺失返回 None（交给后续推断）。"""
    if not isinstance(value, str):
        return None
    return _PULL_FILE_STATUS_ALIASES.get(value.strip().lower())


_PULL_FILE_PATCH_FLAG_KEYS = ("new_file", "deleted_file", "renamed_file")


def _pull_file_status_from_flags(*sources):
    """按上游布尔标记判定变更类型；标记缺失（非 GitCode/GitLab 形态）返回 None。

    只把 ``True`` 当作权威信号：``renamed`` > ``new_file`` > ``deleted_file``（改名条目
    可能同时带新增/删除标记，语义上先判改名）。标记存在但全为 ``False`` 不是变更类型，
    由调用方在显式 status 之后按 ``modified`` 兜底——避免把上游显式 ``unchanged`` 等
    权威值提前改写成 modified。
    """
    for flag, status in (("renamed_file", "renamed"), ("new_file", "added"), ("deleted_file", "removed")):
        if any(isinstance(source, dict) and source.get(flag) is True for source in sources):
            return status
    return None


def _pull_file_has_flags(*sources) -> bool:
    """上游是否带权威布尔标记（即使全为 False，也说明这是普通修改）。"""
    return any(isinstance(source, dict) and
               any(key in source for key in _PULL_FILE_PATCH_FLAG_KEYS)
               for source in sources)


def _pull_diff_header(diff: str) -> str | None:
    """返回首个 ``@@`` 之前的头部区；无 hunk 行时返回整段（纯头部 diff）。

    纯头部 diff（空文件新增/删除、100% 改名）没有 ``@@``，头部区就是全文；此时仍要
    探测行首锚定的 git 标记，否则会把可证的新增/删除/改名误判成 modified。
    """
    head = _PULL_FILE_HUNK_RE.search(diff)
    return diff[:head.start()] if head else diff


def _pull_file_is_renamed(item: dict, diff: str) -> bool:
    """重命名标记：上游改名布尔位、路径字段、或头部区的 rename from/to 头。

    ``old_path`` 在 GitLab/Gitcode 的**普通修改**条目上也存在且等于 ``filename``；
    只有旧路径与新路径确实不同才是改名，不能只看真值（否则所有条目都被判 renamed）。
    """
    if item.get("renamed_file") is True:
        return True
    old = item.get("previous_filename") or item.get("old_path") or item.get("old_filename")
    new = item.get("filename") or item.get("new_path") or ""
    if old and old != new:
        return True
    header = _pull_diff_header(diff)
    return bool(header and _PULL_FILE_RENAME_HEADER_RE.search(header))


def _pull_file_status_from_diff(diff: str) -> str | None:
    """按统一 diff 的头部/首个 hunk 判断变更类型；无法证明时返回 modified。

    - 头部区（首个 ``@@`` 之前；无 hunk 时即全文）只认行首锚定的 git 标记：
      new/deleted file mode、``--- /dev/null``/``+++ /dev/null``；
    - 头部缺失时 ``@@ -0,0 +1,N`` 存在歧义：既可能是新文件，也可能是空文件追加
      （GitCode 对省略 status 的文件更可能是修改）。F2 取舍：无头部时优先判 modified，
      只有带了 new file mode/``--- /dev/null`` 头部的新增才判 added。
    """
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
    """Issue #6112: 为每个 PR 文件条目回填规范 ``status``。

    优先级（权威在前，推断兜底）：
    1. 上游布尔标记为真（``patch`` 或 item 级 new_file/deleted_file/renamed_file）
       → added/removed/renamed
    2. 上游显式 status（同义词归一；已登记的 unchanged/copied 原样保留，未知值继续推断）
    3. 改名标记（旧路径与新路径不同、或 diff 的 rename from/to）→ ``renamed``
    4. 上游布尔标记存在但全为 false → ``modified``（证明文件仍在）
    5. 统一 diff 头（new/deleted file mode、/dev/null、hunk 起始行 0）→ added/removed/modified
    6. 无任何可证信号 → ``modified``

    入口是「PR 变更文件列表」，出现在此即已发生变更，故无任何可证信号时保守取
    ``modified``——**绝不回填 ``unchanged``**。尤其二进制/超大文件上传省略 diff
    （``diff_unavailable_reason=binary/too_large``）但仍是真实变更，标 ``unchanged``
    会与其原因自相矛盾（QA F2）。上游显式给出的 ``unchanged`` 是权威值，不能改写。
    """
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
    """Issue #731/#1786 共用防御 prologue：只产出响应中 dict 形态的文件对象。

    非列表响应整体透传（调用方直接 ``return resp``），非 dict 条目跳过——两函数的
    list/dict 防御语义保持不变（QA 判断项：重复防御 prologue 收敛为单点）。
    """
    if isinstance(resp, list):
        for item in resp:
            if isinstance(item, dict):
                yield item
