
import gzip, http.client, json, math, random, re, threading, time, urllib.request, urllib.error, urllib.parse, os, posixpath, shutil, tarfile, tempfile

import requests as _requests

from src.kernel import endpoint_guard
from src.kernel.archive_limits import (
    TARBALL_MAX_DOWNLOAD_BYTES,
    TARBALL_MAX_EXTRACT_BYTES,
    TARBALL_MAX_MEMBERS,
    TARBALL_MAX_REDIRECTS,
)
from src.kernel.config import log


from src.kernel.credential_errors import (
    WORKFLOW_CAPABILITY_KEY,
    WORKFLOW_REQUIREMENT_CRED_TYPE,
)

from src.kernel.hook_lookup import (  
    CONFIG_URL_FIELD,
    HookLookupUncertain,
    hook_url,
    pick_hook_id,
)



WebhookLookupUncertain = HookLookupUncertain




API_BASE = "https://gitcode.com/api/v5"

class UpstreamTimeoutError(RuntimeError):
    pass


class UpstreamAPIError(RuntimeError):

    def __init__(self, method: str, url: str, status_code: int, message: str,
                 provider: str = "GitCode", request_id: str = "",
                 headers=None):
        self.method = method
        self.url = url
        self.status_code = int(status_code)
        self.message = message or ""
        self.provider = provider
        
        
        
        self.retry_uncertain = False
        self.retry_error = ""
        self.retry_status = 0
        
        
        try:
            from src.kernel.repo_archive import extract_request_id
            self.request_id = (str(request_id or "").strip()
                               or extract_request_id(self.message, headers))
        except Exception:  
            self.request_id = str(request_id or "").strip()
        self.headers = headers
        super().__init__(
            f"{provider} API {method} {url} failed ({self.status_code}): {self.message}"
        )

class TemplateSourceUnavailable(RuntimeError):
    pass






PROBE_READABLE = "readable"
PROBE_NOT_FOUND = "not_found"
PROBE_DENIED = "denied"
PROBE_INCONCLUSIVE = "inconclusive"

_NOT_FOUND_MARKERS = ("repository not found", "could not be found",
                      "does not exist", "not found")
_DENIED_MARKERS = ("could not read username", "authentication failed",
                   "permission denied", "access denied", "403", "401")


def _git_env() -> dict:
    _env = dict(os.environ)
    
    
    _env["GIT_TERMINAL_PROMPT"] = "0"
    _env["GIT_ASKPASS"] = ""
    return _env


def _log_probe(probe_kind: str, source_platform: str, source_repo: str,
               verdict: str, elapsed_ms: int) -> None:
    log.info(f"template source probe kind={probe_kind} platform={source_platform} "
             f"repo={source_repo} verdict={verdict} elapsed_ms={elapsed_ms}")


def _probe_source_repo(source_platform: str, source_repo: str) -> str:
    if source_platform == "github":
        return _probe_source_repo_api(source_platform, source_repo)

    from src.domains.mgmt.user.db import get_global_bot_token_for
    token = get_global_bot_token_for(source_platform) or ""
    url = ""
    header = ""
    try:
        from src.domains.runtime import public as _rp
        url = _rp.clone_url(source_repo)
        if token:
            header = _rp.clone_auth_header(source_repo, token)
    except Exception:  
        url = ""
    if not url:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(source_platform)
        host = (getattr(card, "host", "") or "").strip() if card is not None else ""
        if not host:
            raise TemplateSourceUnavailable(
                f"模板源平台 '{source_platform}' 未配置平台卡 host，无法预检源仓 {source_repo}")
        from src.kernel.repo_key import normalize_scheme
        scheme = normalize_scheme(getattr(card, "scheme", ""), "https")
        url = f"{scheme}://{host}/{source_repo}.git"

    import subprocess
    import time as _time
    cmd = ["git", "-c", "credential.helper="]
    if header:
        cmd += ["-c", f"http.extraheader={header}"]
    cmd += ["ls-remote", url, "HEAD"]
    _t0 = _time.monotonic()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, check=False,
                           timeout=upstream_timeout_seconds(), env=_git_env())
    except (subprocess.TimeoutExpired, FileNotFoundError) as _probe_err:
        _log_probe("git", source_platform, source_repo, PROBE_INCONCLUSIVE,
                   int((_time.monotonic() - _t0) * 1000))
        log.warning(f"precheck probe could not run for {source_repo} "
                    f"({source_platform}): {_probe_err}")
        return PROBE_INCONCLUSIVE
    _ms = int((_time.monotonic() - _t0) * 1000)
    if p.returncode == 0:
        _log_probe("git", source_platform, source_repo, PROBE_READABLE, _ms)
        return PROBE_READABLE
    text = f"{p.stdout}\n{p.stderr}".lower()
    if any(_m in text for _m in _NOT_FOUND_MARKERS):
        _log_probe("git", source_platform, source_repo, PROBE_NOT_FOUND, _ms)
        return PROBE_NOT_FOUND
    if any(_m in text for _m in _DENIED_MARKERS):
        _log_probe("git", source_platform, source_repo, PROBE_DENIED, _ms)
        return PROBE_DENIED
    _log_probe("git", source_platform, source_repo, PROBE_INCONCLUSIVE, _ms)
    log.warning(f"precheck probe inconclusive for {source_repo} ({source_platform}): "
                f"{text.strip()[:200]}")
    return PROBE_INCONCLUSIVE


def _probe_source_repo_api(source_platform: str, source_repo: str) -> str:
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(source_platform)
    api_base = (getattr(card, "api_base", "") or "").rstrip("/") if card is not None else ""
    if not api_base:
        raise TemplateSourceUnavailable(
            f"模板源平台 '{source_platform}' 未配置平台卡 api_base，无法预检源仓 {source_repo}")
    from src.domains.mgmt.user.db import get_global_bot_token_for
    token = get_global_bot_token_for(source_platform) or ""
    api_auth = getattr(card, "api_auth", "") or ""
    url = f"{api_base}/repos/{source_repo}"
    headers = {"User-Agent": "grape-template-precheck"}
    if api_auth == "query_token":
        url += f"?access_token={token}"
    elif api_auth == "bearer_header" and token:
        headers["Authorization"] = f"Bearer {token}"
    elif api_auth == "token_header" and token:
        headers["token"] = token
    elif api_auth == "private_token" and token:
        headers["PRIVATE-TOKEN"] = token
    import time as _time
    import urllib.request
    _t0 = _time.monotonic()
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=headers),
                timeout=upstream_timeout_seconds()) as resp:
            _code = getattr(resp, "status", 200) or 200
            _verdict = (PROBE_READABLE if _code == 200
                        else PROBE_NOT_FOUND if _code in (404, 410) else PROBE_DENIED)
            _log_probe("api", source_platform, source_repo, _verdict,
                       int((_time.monotonic() - _t0) * 1000))
            return _verdict
    except Exception as _probe_err:  
        _code = getattr(_probe_err, "code", 0) or 0
        _verdict = {404: PROBE_NOT_FOUND, 410: PROBE_NOT_FOUND,
                    401: PROBE_DENIED, 403: PROBE_DENIED}.get(
                        int(_code or 0), PROBE_INCONCLUSIVE)
        _log_probe("api", source_platform, source_repo, _verdict,
                   int((_time.monotonic() - _t0) * 1000))
        if _verdict == PROBE_INCONCLUSIVE:
            log.warning(f"precheck api probe inconclusive for {source_repo} "
                        f"({source_platform}): {type(_probe_err).__name__}: {_probe_err}")
        return _verdict


def _resolve_template_source(template: dict, provider: str = "") -> tuple:
    sp = str(template.get("source_platform") or "").strip()
    if sp:
        return sp, None
    _tid = template.get("id", "")
    source_repo = (template.get("source_repo") or template.get("clone_url") or "").strip()
    if not source_repo:
        raise TemplateSourceUnavailable(f"模板 '{_tid}' 缺少 source_repo / clone_url 配置")
    source_repo = source_repo.removesuffix(".git")
    from src.domains.runtime.public import list_vcs_platforms
    _known = set(list_vcs_platforms())
    _inconclusive = []
    for _p in ("gitcode", "github"):
        if _p not in _known:
            continue
        _verdict = _probe_source_repo(_p, source_repo)
        if _verdict == PROBE_READABLE:
            log.warning(
                f"template '{_tid}' missing source_platform; source repo found on "
                f"'{_p}' — proceeding, backfill recommended")
            return _p, _verdict
        if _verdict == PROBE_INCONCLUSIVE:
            _inconclusive.append(_p)
    if _inconclusive:
        log.warning(
            f"template '{_tid}' missing source_platform; probes inconclusive on "
            f"{_inconclusive} — skipping precheck, the real download will report the "
            f"actual error")
        return "", PROBE_INCONCLUSIVE
    raise TemplateSourceUnavailable(
        f"模板源仓已下线或不存在: {source_repo}（模板 '{_tid}' 未声明 source_platform，"
        "且 GitCode/GitHub 两平台均查不到该源仓）。请换用其他模板或联系管理员更新该模板")


def resolve_template_source_platform(template: dict, provider: str = "") -> str:
    _platform, _verdict = _resolve_template_source(template, provider)
    return _platform


def precheck_template_source(template: dict, provider: str = "") -> None:
    if not isinstance(template, dict):
        raise TemplateSourceUnavailable("模板配置缺失")
    if (template.get("source") or "git") == "local":
        return
    _tid = template.get("id", "")
    source_platform = str(template.get("source_platform") or "").strip()
    source_repo = (template.get("source_repo") or template.get("clone_url") or "").strip()
    if not source_repo:
        raise TemplateSourceUnavailable(f"模板 '{_tid}' 缺少 source_repo / clone_url 配置")
    source_repo = source_repo.removesuffix(".git")

    _verdict = None
    if not source_platform:
        source_platform, _verdict = _resolve_template_source(template, provider)
        if not source_platform:
            log.info(f"precheck=inconclusive template={_tid} provider={provider} "
                     f"reason=source_platform_unknown")
            return

    from src.domains.mgmt.user.db import get_global_bot_token_for
    if not (get_global_bot_token_for(source_platform) or "") and source_platform != provider:
        raise TemplateSourceUnavailable(
            f"模板源平台 '{source_platform}' 缺少可用凭据（全局 bot token），"
            f"无法拉取源仓 {source_repo}；请配置该平台 bot token 后重试")

    
    
    _verdict = _verdict or _probe_source_repo(source_platform, source_repo)
    if _verdict == PROBE_READABLE:
        log.info(f"precheck=pass template={_tid} provider={provider} "
                 f"source_platform={source_platform}")
        return
    if _verdict == PROBE_NOT_FOUND:
        log.info(f"precheck=block template={_tid} provider={provider} "
                 f"source_platform={source_platform} verdict={_verdict}")
        raise TemplateSourceUnavailable(
            f"模板源仓已下线或不存在: {source_repo}（{source_platform}）。"
            "请换用其他模板，或联系管理员更新该模板源仓")
    log.info(f"precheck=inconclusive template={_tid} provider={provider} "
             f"source_platform={source_platform} verdict={_verdict}")
    log.warning(
        f"precheck_template_source: {source_platform} probe verdict={_verdict} for "
        f"{source_repo}, continuing (private source or network — do not block)")


def upstream_timeout_seconds(default: float = 25.0) -> float:
    raw = os.environ.get("GRAPE_UPSTREAM_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    return v if v > 0 else default







_PAT_SCOPE_DENIED_HINTS = ("un_know", "unauthorized access")
_PAT_SCOPE_DENIED_WEAK_HINTS = ("未授权",)


def _repo_key_from_api_url(url: str, provider: str) -> str:
    try:
        import re as _re
        m = _re.search(r"/repos/([^/]+)/([^/?#]+)", str(url or ""))
        if not m:
            return ""
        return f"{provider}:{m.group(1)}/{m.group(2)}"
    except Exception:  
        return ""


def _audit_pat_scope_fallback(token, url: str, ok: bool, write: bool = False,
                              status_code: int = 403) -> None:
    try:
        from src.kernel.persistence.credential_usage_log import log_usage
        log_usage(
            "",
            user_id=str(getattr(token, "user_id", "") or ""),
            credential_kind="user_credentials",
            operation=f"pat_{int(status_code or 403)}_oauth_fallback_" + ("ok" if ok else "failed"),
            executor_context="vcs_proxy_write" if write else "vcs_proxy",
            repo_key=_repo_key_from_api_url(url, "gitcode"))
    except Exception as e:  
        log.debug(f"pat_403_fallback audit skipped: {e}")


def _pat_failure_code(status_code) -> int:
    try:
        return int(status_code or 0)
    except (TypeError, ValueError):
        return 0


def _is_pat_token(token) -> bool:
    return str(getattr(token, "credential_kind", "") or "") == "pat"


def _mark_pat_fallback_outcome(token, status_code: int, outcome: str) -> None:
    try:
        token._pat_fb_status = status_code
        token._pat_fb_attempted = outcome in ("ok", "failed")
        token._pat_fb_ok = outcome == "ok"
        token._pat_fb_outcome = outcome
    except Exception:
        pass


def _record_pat_invalid_credential(token, status_code: int, fallback_outcome: str = "") -> None:
    if _pat_failure_code(status_code) != 401 or not _is_pat_token(token):
        return
    try:
        if getattr(token, "_pat_fb_health_recorded", False):
            return
        token._pat_fb_health_recorded = True
    except Exception:
        pass
    uid = str(getattr(token, "user_id", "") or "").strip()
    if not uid:
        return
    provider = str(getattr(token, "provider", "") or "").strip() or "gitcode"
    if fallback_outcome == "ok":
        reason = "上游 401（令牌失效或被吊销），已自动改用同账号 OAuth"
    elif fallback_outcome == "failed":
        reason = "上游 401（令牌失效或被吊销），同账号 OAuth 回退也失败"
    elif fallback_outcome == "unavailable":
        reason = "上游 401（令牌失效或被吊销），无可用的同账号 OAuth 回退"
    else:
        reason = "上游 401（令牌失效或被吊销）"
    try:
        from src.domains.mgmt.user.credential_health import record_credential_failure
        record_credential_failure(uid, provider, "pat", 401, reason)
    except Exception as e:
        log.debug(f"pat_401_fallback health record skipped: {e}")


def _note_unmatched(token, text: str) -> None:
    try:
        if getattr(token, "_pat_fb_unmatched", False):
            return
        token._pat_fb_unmatched = True
    except Exception:  
        pass
    try:
        from src.kernel.pat_fallback_metrics import record as _record
        _record("unmatched")
    except Exception as e:  
        log.debug(f"pat_403_fallback unmatched metric skipped: {e}")
    log.debug(f"pat_403_fallback_unmatched user={getattr(token, 'user_id', '') or '-'} "
              f"excerpt={(text or '')[:120]!r}")


def pat_403_fallback_token(token, status_code, message) -> str:
    if str(os.environ.get("GRAPE_PAT_403_OAUTH_FALLBACK", "1")).strip().lower() in (
            "0", "false", "off", "no"):
        return ""
    _code = _pat_failure_code(status_code)
    if _code not in (401, 403):
        return ""
    if not _is_pat_token(token):
        return ""
    text = str(message or "")
    try:
        from src.kernel.repo_archive import classify as _archive_classify
        if _archive_classify(_code, text):
            return ""
    except Exception as e:
        log.debug(f"pat_403_fallback: archive classify skipped: {e}")
    try:
        from src.kernel.account_security import is_account_security_blocked
        if is_account_security_blocked(_code, text):
            return ""
    except Exception as e:
        log.debug(f"pat_403_fallback: account security classify skipped: {e}")
    getter = getattr(token, "pat_fallback", None)
    if not callable(getter):
        return ""
    if _code == 403:
        _low = text.lower()
        _signature = any(_hint in _low for _hint in _PAT_SCOPE_DENIED_HINTS) or (
            any(_hint in text for _hint in _PAT_SCOPE_DENIED_WEAK_HINTS) and "403" in text)
        if not _signature:
            _note_unmatched(token, text)
            return ""
    try:
        alt = str(getter() or "")
    except Exception as e:
        log.warning(f"pat_403_fallback: alternate token lookup failed: {e}")
        return ""
    return "" if not alt or alt == str(token) else alt


def retry_pat_scope_403(method: str, url: str, token, resp, send):
    _status = _pat_failure_code(getattr(resp, "status_code", 0))
    _alt = pat_403_fallback_token(token, resp.status_code, resp.text)
    if not _alt:
        if _status == 401 and _is_pat_token(token):
            _mark_pat_fallback_outcome(token, _status, "unavailable")
            _record_pat_invalid_credential(token, _status, "unavailable")
        return None
    _path = str(url).split("?", 1)[0]
    _is_write = str(method).upper() != "GET"
    _first = _mark_first_fallback(token)
    _reason = "pat_expired" if _status == 401 else "pat_without_repo_scope"
    _line = (f"pat_{_status}_fallback_oauth method={method} path={_path} status={_status} "
             f"write={1 if _is_write else 0} "
             f"reason={_reason} user={getattr(token, 'user_id', '') or '-'}")
    if _first:
        log.warning(_line)
    else:
        log.debug(_line + " repeat=1")
    _mark_pat_fallback_outcome(token, _status, "pending")
    try:
        _data = send(_alt)
    except Exception as _fe:
        _mark_pat_fallback_outcome(token, _status, "failed")
        _record_pat_invalid_credential(token, _status, "failed")
        log.warning(f"pat_{_status}_fallback_failed method={method} path={_path} "
                    f"write={1 if _is_write else 0} "
                    f"err={type(_fe).__name__} status={getattr(_fe, 'status_code', '')} "
                    f"user={getattr(token, 'user_id', '') or '-'}")
        if _first:
            _audit_pat_scope_fallback(token, url, ok=False, write=_is_write, status_code=_status)
        _record_fallback_metric(ok=False, token=token)
        _orig = UpstreamAPIError(method, url, resp.status_code, resp.text,
                                 headers=getattr(resp, "headers", None))
        _fe_status = getattr(_fe, "status_code", None)
        if str(method).upper() != "GET" and (_fe_status is None or int(_fe_status) >= 500):
            _orig.retry_uncertain = True
            _orig.retry_error = type(_fe).__name__
            _orig.retry_status = _fe_status if _fe_status is not None else 0
        raise _orig
    _mark_pat_fallback_outcome(token, _status, "ok")
    _record_pat_invalid_credential(token, _status, "ok")
    if _first:
        _audit_pat_scope_fallback(token, url, ok=True, write=_is_write, status_code=_status)
    _record_fallback_metric(ok=True, token=token)
    try:
        from src.kernel.pat_fallback_notice import record_notice as _notice
        _notice(getattr(token, "user_id", ""))
    except Exception as e:
        log.debug(f"pat_403_fallback notice skipped: {e}")
    return _data


def _claim_once(token, attr: str) -> bool:
    try:
        if getattr(token, attr, False):
            return False
        setattr(token, attr, True)
        return True
    except Exception:  
        return True


def _mark_first_fallback(token) -> bool:
    return _claim_once(token, "_pat_fb_logged")


def _record_fallback_metric(ok: bool, token=None) -> None:
    _outcome = "ok" if ok else "failed"
    try:
        from src.kernel.pat_fallback_metrics import record as _record
        _record(_outcome)
        from src.kernel.pat_fallback_metrics import record_request as _record_request
        if _claim_once(token, "_pat_fb_req_" + _outcome):
            _record_request(_outcome)
    except Exception as e:  
        log.debug(f"pat_403_fallback metric skipped: {e}")


def _req(method: str, url: str, token: str = "", body: dict | None = None,
         with_headers: bool = False, timeout: "float | None" = None):
    import time as _time
    _t0 = _time.monotonic()
    _log_path = urllib.parse.urlparse(url).path or "/"
    _timeout = upstream_timeout_seconds() if timeout is None else timeout
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    from src.kernel.ca_bundle import verify_option
    try:
        if method == "GET":
            resp = _requests.get(url, headers=headers, timeout=_timeout,
                                 verify=verify_option())
        elif method == "POST":
            resp = _requests.post(url, json=body, headers=headers,
                                  timeout=_timeout, verify=verify_option())
        elif method == "DELETE":
            resp = _requests.delete(url, headers=headers,
                                    timeout=_timeout, verify=verify_option())
        elif method == "PUT":
            resp = _requests.put(url, json=body, headers=headers,
                                 timeout=_timeout, verify=verify_option())
        elif method == "PATCH":
            resp = _requests.patch(url, json=body, headers=headers,
                                   timeout=_timeout, verify=verify_option())
        else:
            raise ValueError(f"Unsupported method: {method}")
        if resp.status_code >= 400:
            
            
            
            _retried = retry_pat_scope_403(
                method, url, token, resp,
                lambda _t: _req(method, url, _t, body, with_headers=with_headers,
                                timeout=timeout))
            if _retried is not None:
                
                
                return _retried
            
            
            raise UpstreamAPIError(method, url, resp.status_code, resp.text,
                                   headers=getattr(resp, "headers", None))
        log.info(f"vcs upstream gitcode {method} {_log_path} -> {resp.status_code} "
                 f"{(_time.monotonic() - _t0) * 1000:.0f}ms")
        data = resp.json() if resp.text.strip() else {}
        return (data, getattr(resp, "headers", None)) if with_headers else data
    except _requests.exceptions.RequestException as e:
        raise RuntimeError(f"Cannot reach GitCode API: {e}")

def _check_collaborator_admin(api_token: str, owner: str, repo: str, username: str) -> bool:
    if not username:
        return False
    
    if username == owner:
        return True
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}/permission"
    try:
        data = _req("GET", url, api_token)
    except RuntimeError:
        return False
    try:
        access_level = int(data.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        access_level = 0
    if access_level >= 40:  
        return True
    if str(data.get("permission", "") or "").lower() == "admin":
        return True
    perm = data.get("permissions") or {}
    return bool(perm.get("admin")) if isinstance(perm, dict) else False



_PERMISSION_TO_GITCODE = {
    "maintainer": "admin",
    "admin": "admin",
    "developer": "push",
    "push": "push",
    "member": "pull",
    "reporter": "pull",
}

def add_collaborator(api_token: str, owner: str, repo: str, username: str,
                     permission: str = "maintainer") -> tuple[bool, str]:
    if not username or not api_token:
        return False, "Token 或用户名缺失"
    gitcode_perm = _PERMISSION_TO_GITCODE.get((permission or "").lower(), permission)
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _req("PUT", url, api_token, {"permission": gitcode_perm})
        return True, ""
    except RuntimeError as e:
        
        if any(k in str(e) for k in ("已经是项目中的成员", "已经是", "已存在", "已被邀请", "已邀请", "已经邀请")):
            return True, ""
        
        code = _extract_http_code(e)
        if code == 401:
            err = "GitCode Token 已过期，请重新登录后再试（HTTP 401）"
        elif code == 403:
            err = "无权限操作，请确认你是仓库管理员（HTTP 403）"
        elif code == 404:
            err = f"仓库 {owner}/{repo} 不存在（HTTP 404）"
        elif code in (500, 502, 503, 504):
            err = f"GitCode 服务暂时不可用，请稍后重试（HTTP {code}）"
        elif code == 429:
            err = "GitCode API 调用过于频繁，请稍后重试（HTTP 429）"
        else:
            err = f"邀请失败（HTTP {code}）" if code else f"邀请失败: {e}"
        log.warning(f"add_collaborator failed: {e}")
        return False, InviteFailureDetail(err, status_code=code)

def remove_collaborator(api_token: str, owner: str, repo: str, username: str) -> bool:
    if not username or not api_token:
        return False
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _req("DELETE", url, api_token)
        return True
    except RuntimeError as e:
        
        if "404" in str(e):
            return True
        return False

def _req_query(method: str, path: str, token: str, params: dict | None = None,
               body: dict | None = None) -> dict:
    if params is None:
        params = {}
    params["access_token"] = token
    query = urllib.parse.urlencode(params)
    url = f"{API_BASE}{path}?{query}"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=upstream_timeout_seconds()) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        raise UpstreamAPIError(method, path, e.code, raw)
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot reach GitCode API: {e.reason}")

def list_user_invites(token: str, page: int = 1, per_page: int = 100) -> list[dict]:
    data = _req_query("GET", "/user/invite", token,
                      {"page": page, "per_page": min(per_page, 100)})
    content = data.get("content", []) if isinstance(data, dict) else []
    return content if isinstance(content, list) else []

def accept_project_invite(token: str, invitation_token: str) -> bool:
    if not token or not invitation_token:
        return False
    try:
        _req_query("POST", "/user/invite/accept", token,
                   {"invitation_token": invitation_token})
        return True
    except RuntimeError as e:
        log.warning(f"accept_project_invite failed: {e}")
        return False

def reject_project_invite(token: str, invitation_token: str) -> bool:
    if not token or not invitation_token:
        return False
    try:
        _req_query("POST", "/user/invite/reject", token,
                   {"invitation_token": invitation_token})
        return True
    except RuntimeError as e:
        log.warning(f"reject_project_invite failed: {e}")
        return False

def accept_invite_for_repo(token: str, owner: str, repo: str, provider: str = "") -> bool:
    """查询邀请列表，找到匹配 owner/repo 的邀请并接受。返回是否成功。"""
    if not token or not owner or not repo:
        return False
    if provider:
        try:
            _wd = _collab_family(provider)
            _name = _ACCEPT_NAMES.get(_wd)
        except Exception:
            _name = None
        if _name and _name != "accept_invite_for_repo":
            try:
                return bool(globals()[_name](token, owner, repo))
            except Exception:
                return False
    try:
        invites = list_user_invites(token, per_page=100)
    except RuntimeError as e:
        log.warning(f"accept_invite_for_repo: list invites failed: {e}")
        return False
    target = f"{owner}/{repo}"
    for inv in invites:
        source = inv.get("source_name", "") or ""
        if source.lower() == target.lower():
            inv_token = inv.get("invitation_token", "")
            if inv_token:
                return accept_project_invite(token, inv_token)
    log.info(f"accept_invite_for_repo: no matching invite for {target} (total={len(invites)})")
    return False

class InviteFailureDetail(str):
    """邀请失败详情：保留字符串展示，同时携带适配器层提取的结构化 HTTP 状态码。"""

    def __new__(cls, text: str = "", status_code: int = 0):
        obj = super().__new__(cls, text or "")
        try:
            obj.status_code = int(status_code or 0)
        except (TypeError, ValueError):
            obj.status_code = 0
        return obj


def _extract_http_code(err: Exception) -> int:
    for attr in ("status_code", "upstream_status"):
        raw = getattr(err, attr, 0)
        try:
            code = int(raw or 0)
        except (TypeError, ValueError):
            code = 0
        if code:
            return code
    import re
    m = re.search(r"\((\d{3})\)", str(err))
    return int(m.group(1)) if m else 0


_INVITE_FAILURE_TEXT_MARKERS = (
    (403, ("无权限", "请确认你是仓库管理员", "permission denied", "forbidden", "not allowed")),
    (404, ("不存在", "not found", "does not exist")),
    (429, ("频繁", "rate limit", "too many", "rate_limited")),
    (503, ("暂时不可用", "temporarily unavailable", "service unavailable")),
)


def _invite_text_status(text: str) -> int:
    low = str(text or "").lower()
    if "user not found" in low:
        return 0
    for status, markers in _INVITE_FAILURE_TEXT_MARKERS:
        if any(marker in text or marker in low for marker in markers):
            return status
    return 0


def _invite_http_status(err_or_text) -> int:
    if isinstance(err_or_text, Exception):
        code = _extract_http_code(err_or_text)
        if code:
            return code
        text = str(err_or_text)
        if type(err_or_text).__name__ == "_RateLimitedError":
            return 429
    else:
        text = str(err_or_text or "")
        try:
            structured_code = int(getattr(err_or_text, "status_code", 0) or 0)
        except (TypeError, ValueError):
            structured_code = 0
        if structured_code:
            return structured_code
    import re
    m = re.search(r"(?:HTTP\s*|\(\s*|（\s*)(\d{3})", text)
    if m:
        return int(m.group(1))
    m = re.search(r"\b([45]\d{2})\b", text)
    if m:
        return int(m.group(1))
    low = text.lower()
    if "user not found" in low:
        return 0
    text_status = _invite_text_status(text)
    if text_status:
        return text_status
    if isinstance(err_or_text, (TimeoutError, ConnectionError)):
        return 503
    return 0


_NETWORK_FAILURE_MARKERS = (
    "cannot reach", "timed out", "timeout", "connection", "network",
    "name or service not known", "temporary failure in name resolution",
    "连接",
)


def _classify_invite_failure(status: int, detail: str, exc=None):
    text = str(detail or "")
    low = text.lower()
    if "user not found" in low:
        return "invite_invalid", False
    status = int(status or 0) or _invite_text_status(text)
    if status == 403:
        return "invite_permission_denied", False
    if status == 404:
        return "invite_not_found", False
    if status == 422:
        return "invite_invalid", False
    if status == 409:
        return "invite_member_conflict", False
    if status == 429:
        return "invite_rate_limited", True
    if (status >= 500 or isinstance(exc, (TimeoutError, ConnectionError))
            or any(marker in low for marker in _NETWORK_FAILURE_MARKERS)):
        return "invite_upstream_error", True
    return "invite_failed", False


_RETRYABLE_CODES = {429, 500, 502, 503, 504}

def get_member_permission_status(token: str, owner: str, repo: str, username: str,
                                 _retries: int = 3) -> dict:
    if not username or not token:
        return {"status": 0, "data": None}
    import time
    url = f"{API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}/permission"
    last = None
    last_code = 0
    for i in range(_retries):
        try:
            return {"status": 200, "data": _req("GET", url, token)}
        except RuntimeError as e:
            code = _extract_http_code(e) or 0
            last_code = code
            if code in _RETRYABLE_CODES or "too large" in str(e) or "429" in str(e):
                log.warning(f"get_member_permission rate-limited (code={code}), retry {i + 1}/{_retries}: {e}")
                last = e
                time.sleep(2 ** i)
                continue
            log.warning(f"get_member_permission failed: {e}")
            return {"status": code, "data": None}
    _reason = ("rate_limited"
               if (last_code == 429 or (last is not None and "429" in str(last)))
               else "upstream_unavailable")
    raise _PermissionProbeError(f"GitCode API permission probe failed: {last}",
                                headers=getattr(last, "headers", None), reason=_reason)


def get_member_permission(token: str, owner: str, repo: str, username: str,
                          _retries: int = 3) -> dict | None:
    res = get_member_permission_status(token, owner, repo, username, _retries=_retries)
    return res["data"] if res["status"] == 200 else None


class _PermissionProbeError(RuntimeError):
    """上游权限探测未完成（429 限流或 5xx/超时不可用），由 ``reason`` 区分。"""

    def __init__(self, message, headers=None, reason="rate_limited"):
        super().__init__(message)
        self.headers = headers
        self.reason = reason or "rate_limited"








_ORG_REPO_BACKFILL_MAX_ORGS_DEFAULT = 20
_ORG_REPO_BACKFILL_MAX_PAGES_DEFAULT = 10
_ORG_REPO_BACKFILL_DEADLINE_DEFAULT = 20.0


def _org_backfill_env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning(f"invalid {name} {raw!r}, fallback to {default}")
        return default
    if value < low:
        return low
    return min(value, high)


def _org_backfill_max_orgs() -> int:
    return _org_backfill_env_int("USER_REPO_ORG_BACKFILL_MAX_ORGS",
                                 _ORG_REPO_BACKFILL_MAX_ORGS_DEFAULT, low=1, high=200)


def _org_backfill_max_pages() -> int:
    return _org_backfill_env_int("USER_REPO_ORG_BACKFILL_MAX_PAGES",
                                 _ORG_REPO_BACKFILL_MAX_PAGES_DEFAULT, low=1, high=200)


def _org_backfill_deadline() -> float | None:
    raw = str(os.environ.get("USER_REPO_ORG_BACKFILL_DEADLINE", "") or "").strip()
    if not raw:
        return _ORG_REPO_BACKFILL_DEADLINE_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        log.warning(f"invalid USER_REPO_ORG_BACKFILL_DEADLINE {raw!r}, "
                    f"fallback to {_ORG_REPO_BACKFILL_DEADLINE_DEFAULT:.1f}s")
        return _ORG_REPO_BACKFILL_DEADLINE_DEFAULT
    if value <= 0:
        return None
    return value


def fetch_repos_with_role(api_token: str, *, with_status: bool = False):
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")
    
    
    stage_started = time.monotonic()
    status: dict = {"degraded": False, "reasons": []}

    def _mark_degraded(reason: str) -> None:
        status["degraded"] = True
        status["reasons"].append(reason)
    
    current_user = ""
    try:
        user_data = _req("GET", f"{API_BASE}/user", api_token)
        current_user = user_data.get("login", "")
    except RuntimeError:
        pass
    repos: list[dict] = []
    seen: set[str] = set()
    expected = 0
    page = 1

    def _absorb(items: list, *, filter_no_pull: bool = False) -> None:
        for r in items:
            full_name = r.get("full_name", "")
            if not full_name or "/" not in full_name:
                continue
            if full_name in seen:
                continue
            
            perm = r.get("permission") or {}
            
            
            
            if (filter_no_pull and isinstance(perm, dict)
                    and "pull" in perm and not perm.get("pull")):
                continue
            seen.add(full_name)
            if not repos:
                log.info(f"First repo: {r.get('full_name')}, owner={r.get('owner')}")
            owner_obj = r.get("owner", {})
            owner_login = owner_obj.get("login", "") if isinstance(owner_obj, dict) else ""
            release_owner = full_name.split("/", 1)[0]
            is_admin = bool(perm.get("admin")) if isinstance(perm, dict) else False
            if current_user and owner_login and current_user == owner_login:
                is_admin = True
            repos.append({"full_name": full_name, "owner": release_owner,
                          
                          
                          "name": full_name.split("/", 1)[1], "is_admin": is_admin,
                          "created_at": r.get("created_at", "") or ""})

    
    
    
    while True:
        url = f"{API_BASE}/user/repos?type=all&per_page=100&page={page}"
        data, resp_headers = _req("GET", url, api_token, with_headers=True)
        log.info(f"fetch_repos page {page}: type={type(data).__name__}, len={len(data) if isinstance(data, (list, dict)) else '?'}")
        if not data:
            break
        items = _project_items(data)
        if page == 1:
            expected = _header_int(resp_headers, "total_count")
        _absorb(items)
        if len(items) < 100:
            break
        page += 1

    if expected and len(repos) < expected:
        log.warning(f"fetch_repos 条数少于 total_count={expected} unique={len(repos)} "
                    f"(current_user={current_user})，换 per_page=50 复核补齐")
        page = 1
        while len(repos) < expected:
            url = f"{API_BASE}/user/repos?type=all&per_page=50&page={page}"
            data = _req("GET", url, api_token)
            items = _project_items(data)
            if not items:
                break
            _absorb(items)
            if len(items) < 50:
                break
            page += 1
        if len(repos) < expected:
            log.error(f"fetch_repos 复核后仍缺条 total_count={expected} unique={len(repos)} "
                      f"(current_user={current_user})")
    elif expected and len(repos) > expected:
        
        log.info(f"fetch_repos 去重后条数多于 total_count={expected} unique={len(repos)} "
                 f"(current_user={current_user})，按上游实际返回为准")

    max_orgs = _org_backfill_max_orgs()
    max_pages = _org_backfill_max_pages()
    deadline = _org_backfill_deadline()
    try:
        orgs = fetch_user_orgs(api_token, login=current_user, limit=max_orgs)
    except Exception as e:
        log.warning(f"fetch_repos org backfill skipped: {type(e).__name__}: {e}")
        orgs = []
        _mark_degraded("org_discovery_error")
    if not isinstance(orgs, list):
        orgs = []
        _mark_degraded("orgs_not_list")
    deadline_hit = False
    deadline_org = ""
    for org in orgs[:max_orgs]:
        if deadline is not None and time.monotonic() - stage_started >= deadline:
            deadline_hit = True
            break
        if not isinstance(org, dict):
            continue
        org_login = str(org.get("login") or "").strip()
        if not org_login:
            continue
        fetched = 0
        reported_total = 0
        page_limit_hit = False
        for org_page in range(1, max_pages + 1):
            if deadline is not None and time.monotonic() - stage_started >= deadline:
                deadline_hit = True
                deadline_org = org_login
                break
            try:
                org_resp = fetch_org_repos(api_token, org_login, page=org_page, per_page=100)
            except Exception as e:
                log.warning(f"fetch_repos org backfill skipped org={org_login} page={org_page}: "
                            f"{type(e).__name__}: {e}")
                _mark_degraded(f"org_error:{org_login}")
                break
            org_items = (org_resp or {}).get("items") or []
            try:
                org_total = int((org_resp or {}).get("total") or 0)
            except (TypeError, ValueError):
                org_total = 0
            if org_total > reported_total:
                reported_total = org_total
            _absorb(org_items, filter_no_pull=True)
            fetched += len(org_items)
            if reported_total and fetched >= reported_total:
                break
            if not org_items:
                break
            if len(org_items) < 100 and not reported_total:
                break
        else:
            page_limit_hit = True
        if deadline_hit:
            break
        if page_limit_hit:
            log.warning(f"fetch_repos org backfill page limit reached org={org_login} "
                        f"pages={max_pages} fetched={fetched} reported_total={reported_total} "
                        f"truncated=true")
            _mark_degraded(f"page_limit:{org_login}")
        elif reported_total and fetched < reported_total:
            log.warning(f"fetch_repos org backfill incomplete org={org_login} "
                        f"fetched={fetched} reported_total={reported_total} truncated=true")
            _mark_degraded(f"incomplete:{org_login}")
    if deadline_hit:
        log.warning(f"fetch_repos org backfill deadline reached after {deadline:.1f}s "
                    f"org={deadline_org or '-'} truncated=true (current_user={current_user})")
        _mark_degraded("deadline")

    log.info(f"fetch_repos total: {len(repos)} repos (current_user={current_user})")
    if with_status:
        return repos, status
    return repos


def _header_int(headers, name: str) -> int:
    for key, value in (headers or {}).items():
        if str(key).lower() == name.lower():
            try:
                return int(str(value).strip())
            except ValueError:
                return 0
    return 0

def _project_items(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "list", "items", "content"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def fetch_org_repos(api_token: str, owner: str, page: int = 1,
                    per_page: int = 100) -> dict:
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")
    name = str(owner or "").strip()
    if not name:
        raise ValueError("owner is required")
    page = max(1, int(page or 1))
    per_page = max(1, min(int(per_page or 100), 100))
    url = (f"{API_BASE}/orgs/{urllib.parse.quote(name, safe='')}/repos"
           f"?page={page}&per_page={per_page}")
    payload = _req("GET", url, api_token)
    items = _project_items(payload)
    total = 0
    if isinstance(payload, dict):
        for key in ("total", "total_count", "total_num"):
            try:
                total = int(payload.get(key) or 0)
            except (TypeError, ValueError):
                total = 0
            if total:
                break
    return {"items": items, "page": page, "per_page": per_page, "total": total}


def get_user_gitcode_login_status(api_token: str) -> tuple[str, int]:
    if not api_token:
        return "", -1
    try:
        data = _req("GET", f"{API_BASE}/user", api_token)
        login = data.get("login", "") or ""
        log.info(f"get_user_gitcode_login: ok (login={login})")
        return login, 0
    except UpstreamAPIError as e:
        log.warning(f"get_user_gitcode_login failed (status={e.status_code}): {e.message[:120]}")
        return "", e.status_code
    except RuntimeError as e:
        log.warning(f"get_user_gitcode_login failed: {e}")
        return "", -1

def get_user_gitcode_login(api_token: str) -> str:
    login, _status = get_user_gitcode_login_status(api_token)
    return login

def fetch_user_orgs(api_token: str, *, admin_only: bool = False,
                    login: str = "", limit: int = 0) -> list[dict]:
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")

    
    login = str(login or "").strip()
    if not login:
        user_url = f"{API_BASE}/user"
        user_data = _req("GET", user_url, api_token)
        login = user_data.get("login") or user_data.get("username") or ""
    if not login:
        raise RuntimeError("无法获取当前用户 login")

    
    orgs: list[dict] = []
    page = 1
    while True:
        if admin_only:
            url = f"{API_BASE}/users/orgs?per_page=50&page={page}&admin=true"
        else:
            url = f"{API_BASE}/users/{urllib.parse.quote(login, safe='')}/orgs?per_page=50&page={page}"
        data = _req("GET", url, api_token)
        items = data if isinstance(data, list) else []
        if not items and isinstance(data, dict):
            for key in ("data", "list", "items", "content"):
                if key in data and isinstance(data[key], list):
                    items = data[key]
                    break
        for o in items:
            if not isinstance(o, dict):
                continue
            org_login = o.get("login") or o.get("path") or o.get("username") or ""
            if not org_login:
                continue
            orgs.append({
                "login": org_login,
                "name": o.get("name") or o.get("nickname") or org_login,
                "avatar_url": o.get("avatar_url") or "",
            })
        if limit and len(orgs) >= limit:
            if len(orgs) > limit or len(items) >= 50:
                log.warning(f"fetch_user_orgs truncated at limit={limit} (page={page})")
            orgs = orgs[:limit]
            break
        if len(items) < 50:
            break
        page += 1
        if page > 20:  
            break
    return orgs


def fetch_github_orgs(api_token: str, *, admin_only: bool = False) -> list[dict]:
    if not api_token:
        raise RuntimeError("GitHub API Token 未配置")

    orgs: list[dict] = []
    memberships_ok = False
    page = 1
    try:
        while True:
            url = (f"{_GITHUB_API_BASE}/user/memberships/orgs"
                   f"?state=active&per_page=100&page={page}")
            data = _github_req("GET", url, api_token)
            items = data if isinstance(data, list) else []
            if not items:
                break
            memberships_ok = True
            for m in items:
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or "").lower()
                if admin_only and role and role != "admin":
                    continue
                org = m.get("organization") if isinstance(m.get("organization"), dict) else m
                login = org.get("login") or ""
                if not login:
                    continue
                orgs.append({
                    "login": login,
                    "name": org.get("name") or login,
                    "avatar_url": org.get("avatar_url") or "",
                })
            if len(items) < 100:
                break
            page += 1
            if page > 10:  
                break
    except Exception as exc:
        
        
        log.warning(f"fetch_github_orgs memberships fallback: {exc}")
        memberships_ok = False
        orgs = []

    if memberships_ok:
        return orgs

    
    page = 1
    while True:
        url = f"{_GITHUB_API_BASE}/user/orgs?per_page=100&page={page}"
        items = _github_req("GET", url, api_token)
        if not isinstance(items, list) or not items:
            break
        for o in items:
            if not isinstance(o, dict):
                continue
            login = o.get("login") or ""
            if not login:
                continue
            orgs.append({
                "login": login,
                "name": o.get("name") or login,
                "avatar_url": o.get("avatar_url") or "",
            })
        if len(items) < 100:
            break
        page += 1
        if page > 10:
            break
    return orgs




_ORG_NAMESPACE_FETCHERS = {
    "gitcode": fetch_user_orgs,
    "github": fetch_github_orgs,
}


def org_namespace_providers() -> list[str]:
    return sorted(_ORG_NAMESPACE_FETCHERS)


def fetch_org_namespaces(provider: str, api_token: str) -> list[dict]:
    fetcher = _ORG_NAMESPACE_FETCHERS.get(str(provider or "").lower())
    if fetcher is None:
        return []
    return fetcher(api_token, admin_only=True)


def create_repo(api_token: str, name: str, description: str = "", private: bool = False,
                owner: str = "", path: str = "", auto_init: bool = False,
                default_branch: str = "main") -> dict:
    if not api_token:
        raise RuntimeError("GitCode API Token 未配置")
    if not name:
        raise RuntimeError("仓库名不能为空")
    owner = (owner or "").strip()
    repo_path = (path or "").strip() or name
    body = {
        "name": name,
        "description": description,
        "private": bool(private),
        "auto_init": bool(auto_init),
        "default_branch": (default_branch or "main"),
        "repository_type": "code",
        "path": repo_path,
    }
    endpoint = (f"{API_BASE}/orgs/{urllib.parse.quote(owner, safe='')}/repos"
                if owner else f"{API_BASE}/user/repos")
    result = _req("POST", endpoint, api_token, body)
    full_name = result.get("full_name", "")
    if not full_name and result.get("name"):
        if owner:
            full_name = f"{owner}/{result.get('name')}"
        else:
            full_name = f"{get_user_gitcode_login(api_token)}/{result.get('name')}"
    if not full_name:
        raise RuntimeError(f"创建仓库成功但未返回仓库信息: {json.dumps(result, ensure_ascii=False)[:200]}")
    return result

def set_default_branch(api_token: str, owner: str, repo: str, branch: str,
                       provider: str = "gitcode") -> bool:
    branch = (branch or "").strip()
    if not (api_token and owner and repo and branch):
        return False
    prov = (provider or "gitcode").strip().lower()
    from src.domains.mgmt.vcs import resolve_provider
    adapter = resolve_provider(prov)
    if adapter is None:
        
        log.warning(f"set default branch skipped provider={prov} {owner}/{repo} -> {branch}: "
                    "no platform card/adapter")
        return False
    try:
        return bool(adapter.set_default_branch(api_token, owner, repo, branch))
    except Exception as exc:
        log.warning(f"set default branch failed provider={prov} {owner}/{repo} -> {branch}: {exc}")
    return False


def _set_default_branch_github(api_token: str, owner: str, repo: str,
                               branch: str) -> bool:
    _github_req("PATCH", f"{_GITHUB_API_BASE}/repos/{owner}/{repo}",
                api_token, {"default_branch": branch})
    return True


def _set_default_branch_gitcode(api_token: str, owner: str, repo: str,
                                branch: str) -> bool:
    _req("PATCH", f"{API_BASE}/repos/{urllib.parse.quote(owner, safe='')}/"
                  f"{urllib.parse.quote(repo, safe='')}",
         api_token, {"default_branch": branch})
    return True


def delete_gitcode_repo(api_token: str, owner: str, repo: str) -> bool:
    if not (api_token and owner and repo):
        raise RuntimeError("delete repo: token/owner/repo 不能为空")
    _req("DELETE", f"{API_BASE}/repos/{owner}/{repo}", api_token)
    return True


def delete_github_repo(api_token: str, owner: str, repo: str) -> bool:
    if not (api_token and owner and repo):
        raise RuntimeError("delete repo: token/owner/repo 不能为空")
    _github_req("DELETE", f"https://api.github.com/repos/{owner}/{repo}", api_token)
    return True




_REPO_DELETE_IMPL = {}
_REPO_DELETE_IMPL["gitcode"] = "delete_gitcode_repo"
_REPO_DELETE_IMPL["github"] = "delete_github_repo"


def delete_repo_for_provider(provider: str, api_token: str,
                             owner: str, repo: str) -> bool:
    name = _REPO_DELETE_IMPL.get(str(provider or "").strip().lower())
    fn = globals().get(name) if name else None
    if fn is None:
        raise RuntimeError(f"provider {provider!r} 暂不支持删除仓库")
    return fn(api_token, owner, repo)


def _run_git(args: list[str], cwd: str, timeout: int = 120) -> str:
    import subprocess
    try:
        
        _env = _git_env()
        p = subprocess.run(
            ["git", "-c", "credential.helper="] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env,
        )
    except FileNotFoundError:
        raise RuntimeError("服务器未安装 git CLI")
    except subprocess.TimeoutExpired:
        raise RuntimeError("git 操作超时")
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()[:500]
        raise RuntimeError(f"git {' '.join(args[:2])} 失败: {err}")
    return (p.stdout or "").strip()

_MAX_TARBALL_BYTES = TARBALL_MAX_DOWNLOAD_BYTES
_MAX_TAR_EXTRACT_BYTES = TARBALL_MAX_EXTRACT_BYTES
_MAX_TAR_MEMBERS = TARBALL_MAX_MEMBERS
_MAX_TARBALL_REDIRECTS = TARBALL_MAX_REDIRECTS
_TARBALL_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_TARBALL_SENSITIVE_HEADERS = ("private-token", "authorization")
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:")


def _url_origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(str(url or ""))
    scheme = (parts.scheme or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return (scheme, (parts.hostname or "").lower(), port)


def _tarball_log_target(url: str) -> str:
    """日志用目标标识：只保留 host/path，不输出 query/fragment 或凭据头。"""
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    port_part = f":{port}" if port else ""
    return f"{host}{port_part}{parts.path or '/'}"


def _close_response(resp) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        close()


def _download_tarball(url, tarball_path: str, headers: dict | None) -> None:
    from src.kernel.otel import external_call_span

    current_url = str(url or "")
    initial_target = _tarball_log_target(current_url)
    try:
        endpoint_guard.validate_endpoint_url(current_url, require_public=True)
    except Exception as exc:
        log.warning(
            f"vcs tarball GET target={initial_target} status=0 redirects=0 "
            f"elapsed_ms=0 reason=source_blocked error={type(exc).__name__}")
        raise
    current_headers = dict(headers or {})
    origin = _url_origin(current_url)
    redirects = 0
    while True:
        target = _tarball_log_target(current_url)
        started = time.monotonic()
        try:
            with external_call_span(
                    "vcs", target,
                    {"vcs.method": "GET", "vcs.path": target,
                     "vcs.redirects": redirects}) as span:
                resp = _requests.get(
                    current_url, headers=current_headers, timeout=60,
                    stream=True, allow_redirects=False)
                if span is not None:
                    try:
                        span.set_attribute("http.status_code", int(resp.status_code))
                    except Exception:
                        pass
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            log.warning(
                f"vcs tarball GET target={target} status=0 redirects={redirects} "
                f"elapsed_ms={elapsed_ms} reason=request_error:{type(exc).__name__}")
            raise
        status = int(resp.status_code)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if status in _TARBALL_REDIRECT_STATUSES:
            location = (resp.headers or {}).get("Location")
            if not location:
                log.warning(
                    f"vcs tarball GET target={target} status={status} "
                    f"redirects={redirects} elapsed_ms={elapsed_ms} "
                    f"reason=redirect_missing_location")
                _close_response(resp)
                raise RuntimeError(
                    f"tarball 重定向缺少 Location: HTTP {status}")
            redirects += 1
            if redirects > _MAX_TARBALL_REDIRECTS:
                log.warning(
                    f"vcs tarball GET target={target} status={status} "
                    f"redirects={redirects} elapsed_ms={elapsed_ms} "
                    f"reason=redirect_limit")
                _close_response(resp)
                raise RuntimeError("tarball 重定向次数超过上限")
            next_url = urllib.parse.urljoin(current_url, str(location))
            next_target = _tarball_log_target(next_url)
            try:
                endpoint_guard.validate_endpoint_url(next_url)
                next_parts = urllib.parse.urlsplit(next_url)
                endpoint_guard.assert_public_host(
                    next_parts.hostname or "", next_parts.port)
            except Exception as exc:
                log.warning(
                    f"vcs tarball GET target={target} status={status} "
                    f"redirects={redirects} elapsed_ms={elapsed_ms} "
                    f"reason=redirect_blocked next_target={next_target} "
                    f"error={type(exc).__name__}")
                _close_response(resp)
                raise
            next_origin = _url_origin(next_url)
            cross_host = next_origin != origin
            if cross_host:
                current_headers = {
                    k: v for k, v in current_headers.items()
                    if str(k).lower() not in _TARBALL_SENSITIVE_HEADERS
                }
                origin = next_origin
            log.info(
                f"vcs tarball GET target={target} status={status} "
                f"redirects={redirects} elapsed_ms={elapsed_ms} "
                f"reason=redirect cross_host={'yes' if cross_host else 'no'} "
                f"stripped_credentials={'yes' if cross_host else 'no'} "
                f"next_target={next_target}")
            _close_response(resp)
            current_url = next_url
            continue
        if status != 200:
            log.warning(
                f"vcs tarball GET target={target} status={status} "
                f"redirects={redirects} elapsed_ms={elapsed_ms} "
                f"reason=unexpected_status")
            _close_response(resp)
            raise RuntimeError(f"tarball 下载失败: HTTP {status}")
        log.info(
            f"vcs tarball GET target={target} status={status} "
            f"redirects={redirects} elapsed_ms={elapsed_ms} reason=ok")
        total = 0
        try:
            with open(tarball_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _MAX_TARBALL_BYTES:
                        log.warning(
                            f"vcs tarball GET target={target} status={status} "
                            f"redirects={redirects} elapsed_ms={elapsed_ms} "
                            f"reason=download_limit total={total} "
                            f"limit={_MAX_TARBALL_BYTES}")
                        raise RuntimeError(
                            f"tarball 超过下载大小上限 {_MAX_TARBALL_BYTES} 字节")
                    f.write(chunk)
        except Exception as exc:
            if not isinstance(exc, RuntimeError) or "下载大小上限" not in str(exc):
                log.warning(
                    f"vcs tarball GET target={target} status={status} "
                    f"redirects={redirects} elapsed_ms={elapsed_ms} "
                    f"reason=download_error:{type(exc).__name__}")
            try:
                os.remove(tarball_path)
            except OSError:
                pass
            raise
        finally:
            _close_response(resp)
        return


def _tar_entry_name(raw_name: str) -> str | None:
    if not raw_name or not raw_name.strip() or "\x00" in raw_name:
        raise RuntimeError("tarball 包含非法条目名")
    if raw_name.startswith(("/", "\\")) or _DRIVE_PATH_RE.match(raw_name):
        raise RuntimeError(f"tarball 包含绝对路径条目: {raw_name!r}")
    if ".." in re.split(r"[/\\]", raw_name):
        raise RuntimeError(f"tarball 包含路径穿越条目: {raw_name!r}")
    parts = raw_name.split("/", 1)
    if len(parts) < 2 or not parts[1]:
        return None
    norm = posixpath.normpath(parts[1].replace("\\", "/"))
    if (norm in ("", ".", "..") or norm.startswith(("../", "/"))
            or _DRIVE_PATH_RE.match(norm)):
        raise RuntimeError(f"tarball 包含非法条目路径: {raw_name!r}")
    return norm


def _safe_extract_tarball(tarball_path: str, workdir: str) -> None:
    root = os.path.realpath(workdir)
    entries = []
    total_bytes = 0
    member_count = 0
    with tarfile.open(tarball_path, "r:gz") as tar:
        for m in tar:
            member_count += 1
            if member_count > _MAX_TAR_MEMBERS:
                raise RuntimeError(
                    f"tarball 条目数超过上限 {_MAX_TAR_MEMBERS}")
            norm_name = _tar_entry_name(m.name)
            if not (m.isreg() or m.isdir()):
                raise RuntimeError(
                    f"tarball 包含不允许的条目类型: {m.name!r}")
            if norm_name is None:
                continue
            if m.isreg():
                total_bytes += max(int(m.size or 0), 0)
                if total_bytes > _MAX_TAR_EXTRACT_BYTES:
                    raise RuntimeError(
                        f"tarball 解压总大小超过上限 {_MAX_TAR_EXTRACT_BYTES} 字节")
            target = os.path.realpath(os.path.join(root, norm_name))
            if target != root and not target.startswith(root + os.sep):
                raise RuntimeError(f"tarball 条目逃逸解压目录: {m.name!r}")
            entries.append((m, norm_name))
        if member_count == 0:
            raise RuntimeError("tarball 为空")
        os.makedirs(workdir, exist_ok=True)
        for m, name in entries:
            m.name = name
            try:
                tar.extract(m, workdir, filter="data")
            except TypeError:
                m.mode = int(m.mode or 0) & 0o777
                tar.extract(m, workdir)


def _download_and_extract_tarball(url, workdir, tmp, headers=None, token=None):
    """下载 tarball 并解压到 workdir，然后 git init（统一用于 GitHub/GitCode）。"""
    if token and not headers:
        headers = {"PRIVATE-TOKEN": token}
    tarball_path = os.path.join(tmp, "source.tar.gz")
    _download_tarball(url, tarball_path, headers)
    _safe_extract_tarball(tarball_path, workdir)
    _run_git(["init"], workdir)

def _download_gitcode_tarball(source_repo, workdir, tmp, token):
    if not token:
        raise RuntimeError("GitCode 模板需要 Bot token 拉取")
    from src.domains.runtime import public as _runtime_public

    url = _runtime_public.clone_url(source_repo)
    header = _runtime_public.clone_auth_header(source_repo, token)
    _run_git(["-c", f"http.extraheader=Authorization: {header}",
              "clone", "--quiet", "--depth", "1", url, workdir], tmp)
    shutil.rmtree(os.path.join(workdir, ".git"), ignore_errors=True)
    _run_git(["init"], workdir)

def push_template_to_repo(template: dict, owner_login: str, target_repo: str,
                          user_token: str, bot_token: str = "", provider: str = "gitcode",
                          user_id: str = "") -> bool:
    import os
    import shutil
    import tempfile
    from src.kernel.config import EXAMPLE_DIR, CONFIG_DIR

    if not user_token or not owner_login or not target_repo:
        raise RuntimeError("缺少用户 token 或目标仓库信息")
    if not template:
        raise RuntimeError("模板配置缺失")

    source = template.get("source", "git")
    
    
    from src.domains.runtime.public import get_platform_card
    _tgt_card = get_platform_card(provider)
    if _tgt_card is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生模板 push 目标。"
            f"请在平台卡（src/vcs/platform_card）中配置该平台（含 host）后重试"
        )
    _tgt_host = _tgt_card.host
    tmp = tempfile.mkdtemp(prefix="ptmpl_")
    try:
        if source == "local":
            template_id = template.get("id", "")
            src_dir = os.path.join(EXAMPLE_DIR, template_id)
            if not os.path.isdir(src_dir):
                
                src_dir = os.path.join(CONFIG_DIR, "project-templates", template_id)
            if not os.path.isdir(src_dir):
                raise RuntimeError(f"本地模板目录不存在: {src_dir}")
            workdir = os.path.join(tmp, "repo")
            shutil.copytree(src_dir, workdir)
            if not os.path.isdir(os.path.join(workdir, ".git")):
                _run_git(["init"], workdir)
        else:
            source_repo = template.get("source_repo", "")
            clone_url = template.get("clone_url", "")
            
            
            source_platform = resolve_template_source_platform(template, provider)
            from src.domains.runtime.public import list_vcs_platforms
            if source_platform not in set(list_vcs_platforms()):
                raise ValueError(
                    f"模板源平台 '{source_platform}' 未支持（允许 gitcode/github）；"
                    "请在平台卡配置该平台或改用受支持的模板源")
            if not source_repo and not clone_url:
                raise RuntimeError("git 模板缺少 source_repo / clone_url 配置")
            workdir = os.path.join(tmp, "repo")
            
            
            from src.domains.mgmt.user.db import get_global_bot_token_for
            _src_token = get_global_bot_token_for(source_platform) or ""
            if not _src_token:
                if source_platform == provider:
                    
                    _src_token = bot_token or user_token
                else:
                    raise TemplateSourceUnavailable(
                        f"模板源平台 '{source_platform}' 缺少可用凭据（全局 bot token），"
                        f"无法拉取源仓 {source_repo or clone_url}；请配置该平台 bot token 后重试")
            
            
            
            
            
            
            
            _src_downloader = _template_source_downloader(source_platform)
            try:
                _src_downloader(
                    source_repo or clone_url, workdir, tmp, _src_token)
            except TemplateSourceUnavailable:
                raise
            except Exception as _src_err:
                
                
                raise TemplateSourceUnavailable(
                    f"模板源仓不可用（已下线或无权访问）: {source_repo or clone_url} "
                    f"— {type(_src_err).__name__}: {str(_src_err)[:200]}") from _src_err

        
        
        
        
        
        
        
        
        
        
        _wf = (credential_workflows_write(user_id, provider)
               if user_id else None)
        _wf_denied = _wf is False
        if _wf is None:
            log.info("push_template_to_repo: credential workflows capability unknown; "
                     "keeping .github/workflows (owner decision A, 2026-11-25)")
        
        
        
        
        
        
        
        
        target_url = f"https://oauth2:{user_token}@{_tgt_host}/{owner_login}/{target_repo}.git"
        if _wf_denied:
            
            
            
            
            _wf_dir = os.path.join(workdir, ".github", "workflows")
            if os.path.isdir(_wf_dir):
                shutil.rmtree(_wf_dir, ignore_errors=True)
                log.info("Removed .github/workflows from template "
                         "(credential declares workflows_write=False)")
        if _run_git_has_origin(workdir):
            _run_git(["remote", "remove", "origin"], workdir)
        _run_git(["remote", "add", "origin", target_url], workdir)
        
        
        _bot_host = _host_of_url(target_url)
        if not _bot_host:  
            
            raise RuntimeError("无法从模板 push 目标 URL 解析 host（fail-closed）")
        _run_git(["config", "user.email", f"devops-bot@{_bot_host}"], workdir)
        _run_git(["config", "user.name", "DevOps Bot"], workdir)
        _run_git(["add", "-A"], workdir)
        if _git_has_changes(workdir):
            _run_git(["commit", "-m", "Init from project template"], workdir)
        _run_git(["branch", "-M", "main"], workdir)
        
        
        
        
        
        
        
        
        pushed_to = "main"
        try:
            try:
                _run_git(["push", "-u", "origin", "HEAD:main"], workdir, timeout=180)
            except RuntimeError as _e1:
                if _is_protected_branch_error(str(_e1)):
                    pushed_to = _push_init_branch(workdir)
                else:
                    try:
                        _run_git(["push", "--force", "-u", "origin", "HEAD:main"],
                                 workdir, timeout=180)
                    except RuntimeError as _e2:
                        if not _is_protected_branch_error(str(_e2)):
                            raise
                        pushed_to = _push_init_branch(workdir)
        except RuntimeError as _e:
            
            
            
            if not _is_workflow_scope_error(str(_e)):
                raise
            raise RuntimeError(_workflow_scope_hint(str(_e))) from _e
        if pushed_to != "main":
            log.warning(
                f"push_template_to_repo: 默认分支受保护（{provider}，{owner_login}/{target_repo}），"
                f"模板代码已改推分支 '{pushed_to}'；请由人工/流水线合入默认分支")
        
        return {"ok": True, "pushed_to": pushed_to}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def _is_protected_branch_error(msg: str) -> bool:
    return any(k in (msg or "") for k in (
        "protected branch", "protected_branch",
        "not allowed to force push",
        "You are not allowed to push code to protected"))


def _is_workflow_scope_error(msg: str) -> bool:
    m = (msg or "").lower()
    if ("without `workflow` scope" in m
            or "without 'workflow' scope" in m
            or "without workflow scope" in m):
        return True
    
    
    return "workflow" in m and ("push declined" in m or "422" in m)


def _workflow_scope_hint(msg: str) -> str:
    first = next((l.strip() for l in (msg or "").splitlines() if l.strip()), "")
    return ("模板含 .github/workflows，但推送凭据没有 workflow 写权限，平台拒绝了推送"
            + (f"：{first}" if first else "") + "。"
            "请为推送账号补上该权限后重试：经典 PAT 勾选 workflow；细粒度 PAT 把 "
            "Workflows 设为 Read and write；或改用有该权限的仓库 Bot；"
            "走 GitHub 登录授权推送的，需登录渠道含 workflow 并重新授权一次。")


def _push_init_branch(workdir: str) -> str:
    import time as _time
    branch = f"feat/init-from-template-{_time.strftime('%Y%m%d%H%M%S')}"
    _run_git(["push", "-u", "origin", f"HEAD:{branch}"], workdir, timeout=180)
    return branch


def _run_git_has_origin(workdir: str) -> bool:
    try:
        out = _run_git(["remote"], workdir)
        return bool(out.strip())
    except RuntimeError:
        return False

def _git_has_changes(workdir: str) -> bool:
    try:
        out = _run_git(["status", "--porcelain"], workdir)
        return bool(out.strip())
    except RuntimeError:
        return True






def find_existing_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                          _retries: int = 3, api_base: str = API_BASE) -> int | None:
    if not webhook_url:
        raise WebhookLookupUncertain("find_existing_webhook: webhook_url missing")
    import time
    from src.kernel.config import log as _log
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    _last_err: Exception | None = None
    for i in range(_retries):
        try:
            hooks = _req("GET", url, api_token)
        except RuntimeError as e:
            _last_err = e
            code = _extract_http_code(e) or 0
            if code in _RETRYABLE_CODES or "too large" in str(e) or "429" in str(e):
                time.sleep(2 ** i)
                continue
            raise
        _found = pick_hook_id(hooks, lambda h: h.get("url") == webhook_url,
                              label="find_existing_webhook", owner=owner, repo=repo)
        if _found is None and not hooks:
            
            
            _log.info(f"find_existing_webhook: no hooks for {owner}/{repo}")
        return _found
    raise WebhookLookupUncertain(
        f"find_existing_webhook: retries exhausted for {owner}/{repo}") from _last_err


def get_webhook_password(api_token: str, owner: str, repo: str, hook_id: int,
                         api_base: str = API_BASE) -> "str | None":
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    try:
        hooks = _req("GET", url, api_token)
    except Exception as e:  
        from src.kernel.config import log as _log
        _log.warning(f"get_webhook_password failed for {owner}/{repo}#{hook_id}: "
                     f"{type(e).__name__}: {e}")
        return None
    for h in hooks or []:
        try:
            if int((h or {}).get("id") or 0) == int(hook_id or 0):
                return str((h or {}).get("password") or "")
        except (TypeError, ValueError) as e:
            from src.kernel.config import log as _log
            _log.warning(f"get_webhook_password: malformed hook entry for "
                         f"{owner}/{repo}#{hook_id}: {type(e).__name__}: {e}")
            continue
    return ""


def setup_webhook(api_token: str, owner: str, repo: str, webhook_url: str, webhook_password: str = "",
                  _retries: int = 3, api_base: str = API_BASE) -> int:
    if not webhook_password:
        
        
        raise RuntimeError(
            "setup_webhook: webhook_password 为空（禁止用访问凭据充当 hook password；"
            "调用方须传仓库级随机密钥）")
    import time
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    body = {
        "url": webhook_url,
        "password": webhook_password,
        "push_events": True,
        "issues_events": True,
        "merge_requests_events": True,
        "note_events": True,
        "tag_push_events": True,
        "build_events": True,
        "project_events": True,
        "wiki_events": True,
        "release_events": True,
    }
    last = None
    for i in range(_retries):
        try:
            result = _req("POST", url, api_token, body)
            hook_id = result.get("id", 0)
            if not hook_id:
                raise RuntimeError(f"Created webhook but got no id: {json.dumps(result, ensure_ascii=False)[:200]}")
            return hook_id
        except RuntimeError as e:
            code = _extract_http_code(e) or 0
            if code in _RETRYABLE_CODES or "too large" in str(e) or "429" in str(e):
                log.warning(f"setup_webhook rate-limited (code={code}), retry {i + 1}/{_retries}: {e}")
                last = e
                time.sleep(2 ** i)
                continue
            raise
    raise RuntimeError(f"setup_webhook failed after retries: {last}")

def _get_managed_webhook(repo_key: str) -> int | None:
    import sqlite3
    db_path = None
    try:
        from src.kernel.session_manager import db, db_lock
        from src.kernel.repo_key import to_repo_key
        repo_key = to_repo_key(repo_key)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT webhook_id FROM managed_repos WHERE repo_key=?",
                      (repo_key,))
            row = c.fetchone()
            return row[0] if row and row[0] else None
    except:
        return None

def remove_webhook(api_token: str, owner: str, repo: str, webhook_id: int,
                   api_base: str = API_BASE) -> bool:
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks/{webhook_id}"
    _req("DELETE", url, api_token)
    return True

def get_hosting_provider_config(provider: str) -> dict:
    from src.domains.mgmt.user.db import get_global_bot_token_for
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider)
    if _pc is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生托管配置。"
            f"请在平台卡（src/vcs/platform_card）中配置该平台后重试"
        )
    
    
    
    
    
    
    
    
    import functools
    _wd = getattr(_pc, "webhook_dialect", "") or ""
    _family = _WEBHOOK_FUNC_FAMILIES.get(_wd)
    if _family is None:
        raise ValueError(
            f"平台 '{provider}' webhook 形态未支持（webhook_dialect={_wd!r}）："
            f"请在平台卡声明已实现的 webhook_dialect"
            f"（{'/'.join(_WEBHOOK_FUNC_FAMILIES)}）后再托管"
        )
    _ab = _pc.api_base
    # 建钩子那一步需要两份额外上下文：报文形态（Gitea 的 body 与 GitHub 不同，见平台卡
    # webhook_create_form）与 provider 名（自动生成密钥后回滚要用 "gitea:<owner>/<repo>"
    # 这种正确的 repo_key，不能写死 github）。
    # 按「函数签名收不收这个关键字」分发，而不是按方言分支：新增平台只要在卡上声明能力位
    # 就能拿到上下文，不必再到这张分派表里加一个方言分支。
    import inspect
    _ctx = {"api_base": _ab, "provider": provider,
            "body_form": str(getattr(_pc, "webhook_create_form", "") or "github")}

    def _bind(_fn):
        _params = inspect.signature(_fn).parameters
        return functools.partial(_fn, **{k: v for k, v in _ctx.items() if k in _params})

    _find_w, _setup_w, _remove_w = (_bind(_fn) for _fn in _family)
    return {
        
        
        
        
        
        
        
        
        
        "bot_token": get_global_bot_token_for(provider),
        "webhook_path_b": bool(getattr(_pc, "webhook_path_b", False)),
        "webhook_secret_mode": str(getattr(_pc, "webhook_secret_mode", "") or ""),
        "webhook_owner_required": bool(getattr(_pc, "webhook_owner_required", False)),
        # Issue #5993 能力位透传：gitee_v5 家族（gitcode/gitee）v5 hooks 查询
        # 401/404 需上报可操作 502 详情（卡派生，调用方不写方言分支）。
        "webhook_query_40x_detail": bool(getattr(_pc, "webhook_query_40x_detail", False)),
        # 方言标识：host/repair 的 webhook 鉴权需按方言判定（github_web 恒用
        # 仓库所有者令牌建 hook——GitHub 只允许仓库 admin 管理 webhook）。
        "webhook_dialect": _wd,
        "bot_username": resolve_bot_username(provider),
        "find_webhook": _find_w,
        "setup_webhook": _setup_w,
        "remove_webhook": _remove_w,
        # Issue #5993 能力位：v5 家族（gitee_v5）hooks 列表回显 password——复用已有
        # hook 前先回读比对（卡能力位 webhook_password_echo）；github_web 无此字段，
        # 改用 ping 自愈。方言级校验下沉到 resolve_webhook_reuse，三个托管入口走同
        # 一条路径，避免只有 host_repo 生效。调用方不写方言分支（provider 中立门禁）。
        "read_webhook_password": (
            functools.partial(get_webhook_password, api_base=_ab)
            if bool(getattr(_pc, "webhook_password_echo", False)) else None
        ),
        # Issue #5993 能力位：github_web 家族走 ping 自愈复用校验
        # （卡能力位 webhook_ping_selfheal），不写方言分支。
        "verify_webhook_reuse": (
            (lambda cfg, token, owner, repo, webhook_url, hook_id, secret,
                    repo_key="", actor_user_id="": ensure_github_hook_consistent(
                        cfg, owner, repo, webhook_url, hook_id, secret, token,
                        repo_key=repo_key, actor_user_id=actor_user_id))
            if bool(getattr(_pc, "webhook_ping_selfheal", False)) else None
        ),
        # 卡能力位透传：resolve_webhook_reuse 的兜底校验器装配按能力位判
        # （github_web 家族），调用方不写方言分支。
        "webhook_ping_selfheal": bool(getattr(_pc, "webhook_ping_selfheal", False)),
        # 卡派生回调后缀（卡缺失已被上方 fail-closed 拦截，fallback 恒不触发）
        "webhook_url_suffix": _webhook_path_from_card(provider, f"/webhook/{provider}"),
        
        
        
        "db_token_field": _pc.webhook_token_field or "webhook",
        "db_bot_token_field": _pc.token_storage_field or "bot",
        
        
        
        "setup_webhook_kwargs": _setup_kwargs_fn(_wd),
    }


def resolve_use_path_b(hcfg: dict, bot_token: str) -> bool:
    cfg = hcfg or {}
    mode = str(cfg.get("webhook_secret_mode") or "").strip()
    if mode == "random_secret":
        return True
    if mode == "token_compare":
        return not (bot_token or "")
    return bool(cfg.get("webhook_path_b")) or not (bot_token or "")


def _hook_missing_error(err: Exception) -> bool:
    return getattr(err, "status_code", None) == 404


def remove_repo_webhook(hcfg: dict | None, token: str, owner: str, repo: str,
                        hook_id: int) -> None:
    remove = (hcfg or {}).get("remove_webhook")
    if not callable(remove):
        raise RuntimeError("remove_webhook not available for this provider")
    try:
        remove(token, owner, repo, int(hook_id))
        
        log.info(f"remove_repo_webhook: deleted hook {owner}/{repo}#{hook_id}")
    except Exception as e:  
        if _hook_missing_error(e):
            log.info(f"remove_repo_webhook: hook {owner}/{repo}#{hook_id} already gone (404)")
            return
        raise


def create_repo_webhook(hcfg: dict | None, token: str, owner: str, repo: str,
                        webhook_url: str) -> dict:
    cfg = hcfg or {}
    setup = cfg.get("setup_webhook")
    kwargs_fn = cfg.get("setup_webhook_kwargs")
    if not (callable(setup) and callable(kwargs_fn)):
        raise RuntimeError("setup_webhook not available for this provider")
    secret = new_webhook_secret()
    new_id = setup(token, owner, repo, webhook_url,
                   **kwargs_fn(secret, token, True))
    
    log.info(f"create_repo_webhook: created hook {owner}/{repo}#{int(new_id or 0)}")
    return {"hook_id": int(new_id or 0), "secret": secret}


def rebuild_repo_webhook(hcfg: dict | None, token: str, owner: str, repo: str,
                         webhook_url: str, *, hook_id: int = 0) -> dict:
    if hook_id:
        remove_repo_webhook(hcfg, token, owner, repo, hook_id)
    return create_repo_webhook(hcfg, token, owner, repo, webhook_url)


class HookBuildError(RuntimeError):

    def __init__(self, err: Exception, removed: bool):
        super().__init__(str(err))
        self.removed = bool(removed)
        self.cause = err


def build_repo_webhook_with_candidates(hcfg: dict | None, repo_key: str, owner: str, repo: str,
                                       webhook_url: str, hook_id, candidates) -> dict:
    _removed = False
    _last: Exception | None = None
    for source, token in candidates or []:
        try:
            if hook_id and not _removed:
                remove_repo_webhook(hcfg, token, owner, repo, int(hook_id))
                _removed = True
            built = create_repo_webhook(hcfg, token, owner, repo, webhook_url)
            return {"hook_id": built["hook_id"], "secret": built["secret"],
                    "token_source": source}
        except Exception as e:  
            _last = e
            log.warning(f"webhook build candidate source={source} failed for {repo_key}: {e}")
    raise HookBuildError(_last or RuntimeError("no token candidate available"), _removed)


def ensure_github_hook_consistent(hcfg: dict | None, owner: str, repo: str,
                                  webhook_url: str, hook_id, secret: str, token: str,
                                  *, ping_probe=None, ping_verify=None,
                                  repo_key: str = "", actor_user_id="") -> dict:
    cfg = hcfg or {}
    _noop = {"action": "skip", "hook_id": int(hook_id or 0), "secret": secret or ""}
    if not (hook_id and secret and token):
        return _noop
    from src.domains.mgmt.user.webhook_alignment import (
        PING_MISMATCH, PING_OK, probe_github_webhook_ping,
    )
    if ping_probe is None:
        if ping_verify is not None:
            
            ping_probe = lambda *a: PING_OK if ping_verify(*a) else PING_MISMATCH  
        else:
            ping_probe = probe_github_webhook_ping
    try:
        _state = ping_probe(token, owner, repo, int(hook_id))
    except Exception as e:  
        log.warning(f"webhook reuse ping raised ({owner}/{repo}#{hook_id}): {e}")
        _state = "unavailable"
    if _state == PING_OK:
        return {"action": "healthy", "hook_id": int(hook_id), "secret": secret}
    if _state != PING_MISMATCH:
        
        log.warning(f"webhook reuse ping unavailable ({owner}/{repo}#{hook_id}), keep hook")
        return {"action": "unknown", "hook_id": int(hook_id), "secret": secret}
    
    
    _rk = repo_key or f"{owner}/{repo}"
    try:
        built = rebuild_repo_webhook(cfg, token, owner, repo, webhook_url,
                                     hook_id=int(hook_id))
    except Exception as e:  
        audit_webhook_write(
            AUDIT_WEBHOOK_REBUILD,
            {"repo_key": _rk, "provider": _provider_of(_rk),
             "hook_id": int(hook_id or 0), "action": "error",
             "reason": "self_heal_rebuild_failed"},
            actor_user_id=actor_user_id)
        return {"action": "error", "hook_id": int(hook_id), "secret": secret,
                "error": str(e)[:ERR_TEXT_MAX]}
    audit_webhook_write(
        AUDIT_WEBHOOK_REBUILD,
        {"repo_key": _rk, "provider": _provider_of(_rk),
         "hook_id": int(hook_id or 0), "action": "rebuild",
         "reason": "self_heal_ping_mismatch", "new_hook_id": int(built["hook_id"] or 0)},
        actor_user_id=actor_user_id)
    return {"action": "rebuilt", "hook_id": built["hook_id"], "secret": built["secret"]}


def _setup_kwargs_fn(dialect: str):
    def _github_style(secret: str, _wh_token: str, owner_webhook: bool) -> dict:
        return {"webhook_secret": secret} if (owner_webhook and secret) else {}

    def _gitee_style(secret: str, wh_token: str, owner_webhook: bool) -> dict:
        
        
        if not secret:
            raise RuntimeError(
                "_gitee_style: secret 为空（禁止用方言 token 充当 hook password；"
                "调用方须生成仓库级随机密钥）")
        return {"webhook_password": secret}

    if dialect == "github_web":
        return _github_style
    return _gitee_style




WEBHOOK_REUSE_CREATE = "create"
WEBHOOK_REUSE_REUSE = "reuse"
WEBHOOK_REUSE_REBUILD = "rebuild"
WEBHOOK_REUSE_ERROR = "error"



ERR_TEXT_MAX = 200



AUDIT_WEBHOOK_REBUILD = "webhook.rebuild"
AUDIT_WEBHOOK_STALE_CLEAR = "webhook.stale_clear"


def audit_webhook_write(event_type: str, detail: dict, *, actor_user_id="") -> None:
    try:
        from src.domains.mgmt.auth.audit import log_audit as _log_audit

        
        
        _log_audit(event_type, user_id=0,
                   operator_id=actor_user_id or 0, detail=dict(detail))
    except Exception as e:  
        log.warning(f"webhook audit failed ({event_type}): {e}")


def _provider_of(repo_key: str) -> str:
    try:
        from src.kernel.repo_key import parse_repo_key as _parse

        return _parse(repo_key or "")[0]
    except Exception:  
        return ""


def owner_webhook_mode(hcfg: dict | None, use_path_b: bool) -> bool:
    cfg = hcfg or {}
    mode = str(cfg.get("webhook_secret_mode") or "").strip()
    if mode == "random_secret":
        return True
    if mode == "token_compare" and not bool(cfg.get("webhook_owner_required")):
        return bool(use_path_b)
    return bool(use_path_b) or ((hcfg or {}).get("webhook_dialect") == "github_web")


def new_webhook_secret() -> str:
    import secrets as _secrets

    return _secrets.token_urlsafe(32)









def resolve_hosting_webhook_secret(*, generate=None) -> str:
    return (generate or new_webhook_secret)()


def resolve_webhook_reuse(hcfg: dict | None, repo_key: str, existing_id: int | None,
                          owner_webhook: bool, *, stored_secret: str | None = None,
                          remove_args: tuple | None = None,
                          remove_args_provider=None,
                          verify_args_provider=None, actor_user_id="",
                          webhook_url: str = "") -> dict:
    cfg = hcfg or {}
    
    _ = owner_webhook

    if stored_secret is None:
        try:
            from src.domains.mgmt.user.db import get_webhook_secret as _stored

            stored_secret = _stored(repo_key) or ""
        except Exception as e:  
            log.warning(f"resolve_webhook_reuse: read stored secret failed ({repo_key}): {e}")
            stored_secret = ""
    stored = str(stored_secret or "")

    def _result(action: str, secret: str, hook_id: int | None, reason: str) -> dict:
        out = {"action": action, "secret": secret,
               "hook_id": int(hook_id or 0), "reason": reason,
               "verified": None, "rebuilt": False}
        
        
        if action in (WEBHOOK_REUSE_CREATE, WEBHOOK_REUSE_REBUILD, WEBHOOK_REUSE_ERROR):
            _action = {WEBHOOK_REUSE_CREATE: "create",
                       WEBHOOK_REUSE_REBUILD: "rebuild"}.get(action, "error")
            audit_webhook_write(
                AUDIT_WEBHOOK_REBUILD,
                {"repo_key": repo_key, "provider": _provider_of(repo_key),
                 
                 "hook_id": int(existing_id or 0),
                 "action": _action,
                 "reason": reason},
                actor_user_id=actor_user_id)
        return out

    if not existing_id:
        
        return _result(WEBHOOK_REUSE_CREATE, stored or new_webhook_secret(), 0, "no_hook")

    _upstream_mismatch = False
    if stored:
        
        
        
        _read_pw = cfg.get("read_webhook_password")
        _v_args = tuple(remove_args) if remove_args else None
        if callable(_read_pw) and _v_args and len(_v_args) >= 3:
            try:
                _upstream_pw = _read_pw(_v_args[0], _v_args[1], _v_args[2], existing_id)
            except Exception as e:  
                log.warning(f"resolve_webhook_reuse: read upstream password failed "
                            f"({repo_key}, hook={existing_id}): {type(e).__name__}: {e}")
                _upstream_pw = None
            if _upstream_pw is None:
                log.warning(f"resolve_webhook_reuse: upstream password unverifiable "
                            f"({repo_key}, hook={existing_id}); reusing stored secret without verification")
                _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id,
                               "stored_secret_upstream_unverified")
                _res["verified"] = False
                return _res
            if str(_upstream_pw) == stored:
                _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id, "stored_secret")
                _res["verified"] = True
                return _res
            
            _upstream_mismatch = True
        else:
            _verify = cfg.get("verify_webhook_reuse")
            if not callable(_verify) and cfg.get("webhook_ping_selfheal"):
                _verify = (lambda c, token, owner, repo, url, hid, sec,
                                  repo_key="", actor_user_id="": ensure_github_hook_consistent(
                                      c, owner, repo, url, hid, sec, token,
                                      repo_key=repo_key, actor_user_id=actor_user_id))
            _vargs = tuple(remove_args) if remove_args else None
            if callable(_verify) and webhook_url:
                if _vargs is None and callable(verify_args_provider):
                    try:
                        _vargs = tuple(verify_args_provider() or ())
                    except Exception as e:  
                        log.warning(f"resolve_webhook_reuse: verify token unavailable "
                                    f"({repo_key}, hook={existing_id}): {e}")
                        _vargs = None
            if callable(_verify) and _vargs and len(_vargs) >= 3 and webhook_url:
                try:
                    _health = _verify(cfg, _vargs[0], _vargs[1], _vargs[2], webhook_url,
                                      existing_id, stored, repo_key=repo_key,
                                      actor_user_id=actor_user_id) or {}
                except Exception as e:  
                    log.warning(f"resolve_webhook_reuse: verify reuse raised "
                                f"({repo_key}, hook={existing_id}): {e}")
                    _health = {"action": "unknown"}
                _act = str(_health.get("action") or "unknown")
                if _act == "healthy":
                    _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id,
                                   "stored_secret_verified")
                    _res["verified"] = True
                    return _res
                if _act == "rebuilt":
                    _res = _result(WEBHOOK_REUSE_REUSE, str(_health.get("secret") or stored),
                                   int(_health.get("hook_id") or existing_id),
                                   "stored_secret_rebuilt_after_ping")
                    _res["verified"] = True
                    _res["rebuilt"] = True
                    return _res
                if _act == "error":
                    return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "ping_rebuild_failed")
                _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id,
                               "stored_secret_upstream_unverified")
                _res["verified"] = False
                return _res
            _res = _result(WEBHOOK_REUSE_REUSE, stored, existing_id, "stored_secret")
            _res["verified"] = None
            return _res

    
    reason = "upstream_mismatch" if _upstream_mismatch else "stored_secret_missing"
    remove = cfg.get("remove_webhook")
    args = tuple(remove_args) if remove_args else None
    if args is None and callable(remove_args_provider):
        
        try:
            args = tuple(remove_args_provider() or ())
        except Exception as e:  
            log.warning(
                f"resolve_webhook_reuse: remove_args_provider failed ({repo_key}, "
                f"reason={reason}): {e}")
            args = None
    if not callable(remove) or not args:
        
        log.warning(
            f"resolve_webhook_reuse: rebuild required but remove unavailable "
            f"({repo_key}, reason={reason})")
        return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "remove_unavailable")
    try:
        _removed = remove(*args, existing_id)
    except Exception as e:  
        log.warning(
            f"resolve_webhook_reuse: remove old webhook failed (loud fail, no secret written) "
            f"{repo_key} hook={existing_id}: {e}")
        return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "remove_failed")
    if _removed is False:
        log.warning(
            f"resolve_webhook_reuse: remove old webhook returned false (loud fail, no secret written) "
            f"{repo_key} hook={existing_id}")
        return _result(WEBHOOK_REUSE_ERROR, "", existing_id, "remove_failed")
    return _result(WEBHOOK_REUSE_REBUILD, new_webhook_secret(), 0, reason)


_GITHUB_API_BASE = "https://api.github.com"

def remove_github_webhook(api_token: str, owner: str, repo: str, webhook_id: int,
                          api_base: str = _GITHUB_API_BASE) -> bool:
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks/{webhook_id}"
    _github_req("DELETE", url, api_token)
    return True

def remove_github_collaborator(api_token: str, owner: str, repo: str, username: str) -> bool:
    if not username or not api_token:
        return False
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _github_req("DELETE", url, api_token)
        return True
    except RuntimeError as e:
        log.warning(f"remove_github_collaborator failed: {e}")
        return False

def _github_check_installation(api_token: str) -> str:
    try:
        inst_data = _github_req("GET", f"{_GITHUB_API_BASE}/user/installations?per_page=1", api_token)
        inst_count = inst_data.get("total_count", 0) if isinstance(inst_data, dict) else 0
    except Exception:
        inst_count = -1

    if inst_count == 0:
        return (
            "GitHub App 未安装到您的账户，无法创建仓库。"
            "请前往 https://github.com/settings/apps → 点击您的 App → Install App → 安装到个人账户，"
            "然后重新登录。"
        )
    return (
        "GitHub App 已安装但 Administration 权限不足。"
        "请在 GitHub App 设置页 Repository permissions → Administration 设为 Read and write，"
        "然后撤销授权（https://github.com/settings/applications）并重新登录。"
    )

_GITHUB_RENAME_HINT = (
    "仓库可能已改名（上游 3xx 重定向未跟随）：请核对 owner/repo 是否为仓库最新名称，"
    "或用改名后的仓库名重试"
)


def _api_base_of(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url or "")
    except Exception:  
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _full_name_from_api_url(url: str) -> str:
    try:
        segments = [s for s in urllib.parse.urlsplit(url or "").path.split("/") if s]
    except Exception:  
        return ""
    if len(segments) >= 3 and segments[0].lower() == "repos":
        owner = urllib.parse.unquote(segments[1])
        repo = urllib.parse.unquote(segments[2])
        return f"{owner}/{repo}" if owner and repo else ""
    return ""


def _repo_id_from_api_url(url: str) -> str:
    try:
        segments = [s for s in urllib.parse.urlsplit(url or "").path.split("/") if s]
    except Exception:  
        return ""
    if len(segments) >= 2 and segments[0].lower() == "repositories":
        return segments[1] if segments[1].isdigit() else ""
    return ""


def _canonical_from_repo_id(repo_id: str, base_url: str, token: str) -> str:
    from src.kernel import repo_rename

    cached = repo_rename.full_name_for_id("github", repo_id)
    if cached:
        return cached
    base = _api_base_of(base_url)
    if not base:
        return ""
    try:
        data = _github_req("GET", f"{base}/repositories/{repo_id}", token=token,
                           _resolve_rename=False)
    except Exception as e:  
        log.debug(f"_canonical_from_repo_id: lookup {repo_id} failed: {e}")
        return ""
    if not isinstance(data, dict):
        return ""
    full = str(data.get("full_name") or "").strip()
    return full if "/" in full else ""


def _remember_github_rename(requested_url: str, final_url: str, token: str) -> None:
    from src.kernel import repo_rename

    old_full = _full_name_from_api_url(requested_url)
    if not old_full:
        return
    repo_id = _repo_id_from_api_url(final_url)
    new_full = _full_name_from_api_url(final_url)
    if not new_full and repo_id:
        new_full = _canonical_from_repo_id(repo_id, final_url, token)
    if not new_full:
        return
    repo_rename.remember_rename("github", repo_id, old_full, new_full,
                                source="upstream_redirect")


def _redact_url_query(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url or "")
    except Exception:  
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def _redirect_actionable_message(err: urllib.error.HTTPError, url: str,
                                 body_text: str = "") -> str:
    from src.kernel.upstream_http import location_of as _location_of

    location = _location_of(getattr(err, "headers", None))
    shown = _redact_url_query(location)
    parts = [f"{_GITHUB_RENAME_HINT}（HTTP {err.code}）"]
    if shown and _api_base_of(location) and _api_base_of(location) != _api_base_of(url):
        parts.append(f"上游重定向到异域 {shown}，已拒绝跨域跟随（凭据不外带）")
    elif shown:
        parts.append(f"上游重定向落点 {shown}")
    else:
        parts.append("上游 3xx 未携带 Location，无法自动跟随")
    if body_text:
        parts.append(f"上游响应: {body_text.strip()[:200]}")
    return "；".join(parts)







def _github_get_attempts() -> int | None:
    raw = str(os.environ.get("GITHUB_GET_ATTEMPTS", "")).strip()
    if not raw or not re.fullmatch(r"\d*[1-9]\d*", raw):
        return None
    return int(raw)


def _github_retry_backoff_base_seconds() -> float | None:
    raw = str(os.environ.get("GITHUB_RETRY_BACKOFF_BASE_SECONDS", "")).strip()
    if not raw or not re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return None
    value = float(raw)
    return value if math.isfinite(value) else None


def _read_github_body(resp) -> str:
    raw = resp.read()
    if isinstance(raw, bytes):
        encoding = ""
        try:
            encoding = str(resp.headers.get("Content-Encoding") or "").lower() if resp.headers else ""
        except Exception:  
            encoding = ""
        if "gzip" in encoding or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode()
    return raw


def _github_retry_delay_seconds(attempt: int, attempts: int) -> float | None:
    base = _github_retry_backoff_base_seconds()
    if base is None or base == 0 or attempt <= 0:
        return None
    ceiling = base * (2 ** max(0, attempt - 1))
    cap = base * (2 ** max(0, attempts - 1))
    return random.uniform(0.0, min(ceiling, cap))


def _is_transient_transport_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    return isinstance(exc, (http.client.HTTPException, ConnectionError, TimeoutError))


def _github_req_with_headers(method: str, url: str, token: str = "",
                             body: dict | None = None,
                             _resolve_rename: bool = True,
                             timeout: "float | None" = None) -> tuple[dict, dict]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "gzip",
        "User-Agent": "Grape-DevOps",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    
    
    
    
    import time as _time
    _t0 = _time.monotonic()
    from urllib.parse import urlparse as _urlparse
    _p = _urlparse(url)
    
    
    _span_target = "%s%s" % (_p.netloc or "", _p.path or "")
    from src.kernel.otel import external_call_span
    try:
        with external_call_span("vcs", _span_target,
                                {"vcs.method": method, "vcs.path": _span_target}) as _span:
            from src.kernel.upstream_http import open_with_policy as _open_policy
            
            
            _attempts = _github_get_attempts() if method.upper() == "GET" else None
            _attempt = 1
            while True:
                try:
                    _timeout = upstream_timeout_seconds() if timeout is None else timeout
                    with _open_policy(req, timeout=_timeout) as resp:
                        raw = _read_github_body(resp)
                        resp_headers = {str(k).lower(): str(v)
                                        for k, v in (resp.headers.items() if resp.headers else [])}
                        _final_url = str(getattr(resp, "geturl", lambda: url)() or url)
                        _status = int(getattr(resp, "status", 0) or 0)
                    break
                except Exception as _re:
                    if (_attempts is None or _attempt >= _attempts
                            or not _is_transient_transport_error(_re)):
                        raise
                    log.warning(f"vcs upstream github {method} {_p.path or '/'} transient "
                                f"{type(_re).__name__}: {_re}; retry {_attempt}/{_attempts - 1}")
                    delay = _github_retry_delay_seconds(_attempt, _attempts)
                    if delay is not None:
                        time.sleep(delay)
                    _attempt += 1
            if _resolve_rename:
                
                try:
                    if _final_url and _final_url != url:
                        _remember_github_rename(url, _final_url, token)
                except Exception as _rn_e:  
                    log.debug(f"_github_req_with_headers: rename remember skipped: {_rn_e}")
            if _span is not None:
                try:
                    _span.set_attribute("http.status_code", _status)
                except Exception:  
                    pass
            log.info(f"vcs upstream github {method} {_p.path or '/'} -> "
                     f"{_status} {(_time.monotonic() - _t0) * 1000:.0f}ms")
            if raw.strip():
                return json.loads(raw), resp_headers
            return {}, resp_headers
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        from src.kernel.upstream_http import is_redirect_code as _is_redirect

        if _resolve_rename and _is_redirect(e.code):
            raise UpstreamAPIError(method, url, e.code,
                                   _redirect_actionable_message(e, url, raw),
                                   provider="GitHub") from None
        raise UpstreamAPIError(method, url, e.code, raw, provider="GitHub")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot reach GitHub API: {e.reason}")


def _github_req(method: str, url: str, token: str = "", body: dict | None = None,
                _resolve_rename: bool = True, timeout: "float | None" = None) -> dict:
    data, _headers = _github_req_with_headers(method, url, token=token, body=body,
                                              _resolve_rename=_resolve_rename,
                                              timeout=timeout)
    return data


def parse_x_oauth_scopes(headers) -> "set[str] | None":
    raw = None
    for key, value in (headers or {}).items():
        if str(key).lower() == "x-oauth-scopes":
            raw = value
            break
    if raw is None:
        return None
    return {s.strip() for s in str(raw).split(",") if s.strip()}


def get_github_token_scopes(token: str) -> "set[str] | None":
    if not token:
        return None
    try:
        _data, headers = _github_req_with_headers(
            "GET", f"{_GITHUB_API_BASE}/user", token=token)
    except Exception as e:
        log.warning(f"get_github_token_scopes: probe failed: {e}")
        return None
    return parse_x_oauth_scopes(headers)


def fetch_github_repos_with_role(api_token: str) -> list[dict]:
    if not api_token:
        raise RuntimeError("GitHub API Token 未配置")
    repos = []
    page = 1
    while True:
        url = f"{_GITHUB_API_BASE}/user/repos?per_page=100&page={page}&sort=full_name"
        data = _github_req("GET", url, api_token)
        items = data if isinstance(data, list) else []
        if not items:
            break
        for r in items:
            full_name = r.get("full_name", "")
            if not full_name or "/" not in full_name:
                continue
            perm = r.get("permissions") or {}
            is_admin = bool(perm.get("admin")) if isinstance(perm, dict) else False
            repos.append({
                "full_name": full_name,
                "owner": full_name.split("/", 1)[0],
                "name": full_name.split("/", 1)[1],
                "is_admin": is_admin,
                "created_at": r.get("created_at", "") or "",
            })
        if len(items) < 100:
            break
        page += 1
    return repos

def find_existing_github_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                                 api_base: str = _GITHUB_API_BASE) -> int | None:
    if not webhook_url:
        raise WebhookLookupUncertain("find_existing_github_webhook: webhook_url missing")
    from src.kernel.config import log as _log
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    hooks = _github_req("GET", url, api_token)
    _found = pick_hook_id(hooks,
                          lambda h: hook_url(h, CONFIG_URL_FIELD) == webhook_url,
                          label="find_existing_github_webhook", owner=owner, repo=repo)
    if _found is None and not hooks:
        
        _log.info(f"find_existing_github_webhook: no hooks for {owner}/{repo}")
    return _found


def setup_github_webhook(api_token: str, owner: str, repo: str, webhook_url: str, webhook_secret: str = "",
                         api_base: str = _GITHUB_API_BASE, provider: str = "github",
                         body_form: str = "github") -> int:
    _generated = False
    if not webhook_secret:
        webhook_secret = new_webhook_secret()
        _generated = True
    url = f"{api_base}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/hooks"
    if body_form == "gitea":
        # Gitea 的建钩子端点与 GitHub 同路径，但 body 是 {type, config, events, active}：
        # 缺 type 会整条 422（Gitea 用 type 区分 gitea/gitea-slack/discord 等目标），
        # 且 config 里的密钥键也叫 secret（与 GitHub 一致）。
        body = {
            "type": "gitea",
            "active": True,
            "events": ["push", "issues", "pull_request", "issue_comment", "create", "release"],
            "config": {
                "url": webhook_url,
                "content_type": "json",
                "secret": webhook_secret,
            },
        }
    else:
        body = {
            "name": "web",
            "active": True,
            "events": ["push", "issues", "pull_request", "issue_comment", "create", "release"],
            "config": {
                "url": webhook_url,
                "content_type": "json",
                "secret": webhook_secret,
                "insecure_ssl": "0",
            },
        }
    result = _github_req("POST", url, api_token, body)
    hook_id = result.get("id", 0)
    if not hook_id:
        raise RuntimeError(f"Created {provider} webhook but got no id: {json.dumps(result, ensure_ascii=False)[:200]}")
    if _generated:
        
        from src.domains.mgmt.user.db import set_managed_repo_webhook_secret
        _repo_key = f"{provider}:{owner}/{repo}"
        if not set_managed_repo_webhook_secret(_repo_key, webhook_secret):
            try:
                remove_github_webhook(api_token, owner, repo, hook_id, api_base=api_base)
            except Exception as _re:  
                log.warning(f"setup_github_webhook: cleanup after persist failure failed "
                            f"{owner}/{repo}#{hook_id}: {_re}")
            raise RuntimeError(
                "setup_github_webhook: generated webhook_secret could not be persisted "
                f"({_repo_key}); hook {hook_id} removed to avoid signature mismatch (Issue #5374)")
        log.info(f"setup_github_webhook: generated and persisted webhook_secret for {_repo_key}")
    return hook_id


def _gitlab_pid(owner: str, repo: str) -> str:
    from src.kernel.vcs_gitlab_hooks import project_path

    return project_path(owner, repo)


def find_existing_gitlab_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                                 api_base: str = "") -> "int | None":
    from src.kernel.vcs_gitlab_hooks import find_hook

    try:
        return find_hook(api_base, api_token, owner, repo, webhook_url)
    except Exception as e:
        log.warning(f"find_existing_gitlab_webhook failed {owner}/{repo}: {e}")
        raise


def setup_gitlab_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                         webhook_password: str = "", api_base: str = "") -> int:
    from src.kernel.vcs_gitlab_hooks import GitLabHookError, setup_hook

    try:
        return setup_hook(api_base, api_token, owner, repo, webhook_url, webhook_password)
    except GitLabHookError as e:
        if e.status_code == 0:
            
            raise RuntimeError(e.message) from None
        raise UpstreamAPIError(e.method, e.url, e.status_code, e.message, provider="GitLab") from None


def remove_gitlab_webhook(api_token: str, owner: str, repo: str, webhook_id: int,
                          api_base: str = "") -> bool:
    from src.kernel.vcs_gitlab_hooks import remove_hook

    return remove_hook(api_base, api_token, owner, repo, webhook_id)


def _dialect_vcs_provider(provider: str):
    """取该平台的方言 Provider（建钩子的报文形态差异太大，复用不了 _github_req 那套）。"""
    from src.domains.mgmt.vcs import create_provider

    if not provider:
        raise ValueError("建钩子缺少 provider：请由 get_hosting_provider_config 注入平台名")
    return create_provider(provider)


def find_existing_azuredevops_webhook(api_token: str, owner: str, repo: str,
                                      webhook_url: str, api_base: str = "",
                                      provider: str = "") -> "int | None":
    _p = _dialect_vcs_provider(provider)
    try:
        return _p.find_existing_webhook(api_token, owner, repo, webhook_url)
    except Exception as e:
        log.warning(f"find_existing_azuredevops_webhook failed {owner}/{repo}: {e}")
        raise


def setup_azuredevops_webhook(api_token: str, owner: str, repo: str, webhook_url: str,
                              webhook_secret: str = "", api_base: str = "",
                              provider: str = "", body_form: str = "") -> int:
    # ADO 一次要给每个事件类型建一条订阅（没有 GitHub 的 events 数组），
    # 这一层只负责"生成并落库密钥 + 失败回滚"，报文细节全在 Provider 里。
    _generated = False
    if not webhook_secret:
        webhook_secret = new_webhook_secret()
        _generated = True
    _p = _dialect_vcs_provider(provider)
    hook_id = _p.setup_webhook(api_token, owner, repo, webhook_url, webhook_secret)
    if _generated:
        from src.domains.mgmt.user.db import set_managed_repo_webhook_secret

        _repo_key = f"{provider}:{owner}/{repo}"
        if not set_managed_repo_webhook_secret(_repo_key, webhook_secret):
            try:
                _p.remove_webhook(api_token, owner, repo, hook_id)
            except Exception as _re:
                log.warning(f"setup_azuredevops_webhook: cleanup after persist failure failed "
                            f"{owner}/{repo}#{hook_id}: {_re}")
            raise RuntimeError(
                "setup_azuredevops_webhook: generated webhook_secret could not be persisted "
                f"({_repo_key}); hook {hook_id} removed to avoid signature mismatch (Issue #5374)")
        log.info(f"setup_azuredevops_webhook: generated and persisted webhook_secret for {_repo_key}")
    return hook_id


def remove_azuredevops_webhook(api_token: str, owner: str, repo: str, webhook_id: int,
                               api_base: str = "", provider: str = "") -> bool:
    _p = _dialect_vcs_provider(provider)
    return _p.remove_webhook(api_token, owner, repo, webhook_id)


_WEBHOOK_FUNC_FAMILIES: dict[str, tuple] = {
    "github_web": (find_existing_github_webhook, setup_github_webhook, remove_github_webhook),
    "gitee_v5": (find_existing_webhook, setup_webhook, remove_webhook),
    
    "gitlab_v4": (find_existing_gitlab_webhook, setup_gitlab_webhook, remove_gitlab_webhook),
    "azure_devops": (find_existing_azuredevops_webhook, setup_azuredevops_webhook,
                     remove_azuredevops_webhook),
}


def _github_token_scopes(api_token: str) -> str | None:
    req = urllib.request.Request(
        f"{_GITHUB_API_BASE}/user",
        headers={
            "Authorization": f"Bearer {api_token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Grape-DevOps",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.headers.get("x-oauth-scopes")
    except Exception:
        return None







def workflows_write_from_scopes(scopes: "str | None") -> "bool | None":
    if scopes is None:
        return None
    parsed = parse_x_oauth_scopes({"X-OAuth-Scopes": scopes})
    return None if parsed is None else ("workflow" in parsed)






_WORKFLOW_SCOPE_PROBES: dict[str, str] = {
    "github": "get_github_token_scopes",
}


def workflows_probe_supported(provider: str) -> bool:
    p = str(provider or "").strip().lower()
    if not p or not _WORKFLOW_SCOPE_PROBES.get(p):
        return False
    try:
        from src.domains.runtime.public import platform_gates_workflow_write
        return bool(platform_gates_workflow_write(p))
    except Exception as e:  
        log.debug(f"workflows_probe_supported: gate read failed {p}: {e}")
        return False


def probe_workflow_token_scopes(provider: str, token: str) -> "set[str] | None":
    name = _WORKFLOW_SCOPE_PROBES.get(str(provider or "").strip().lower(), "")
    fn = globals().get(name) if name else None
    if fn is None or not token:
        return None
    try:
        return fn(token)
    except Exception as e:  
        log.warning(f"probe_workflow_token_scopes failed provider={provider}: {e}")
        return None



_WORKFLOWS_BLOCKER_TEXTS = {
    "pat": (
        "当前凭据缺少 workflow 权限：涉及 .github/workflows 的推送会被 GitHub "
        "拒绝。请重新绑定含 workflow 权限的 GitHub PAT（经典 PAT 勾选 workflow；"
        "细粒度 PAT 勾选 Workflows: Read and write）后再执行该任务。"),
    "repo_bot": (
        "本仓库绑定的仓库级 Bot 凭据缺少 workflow 权限：涉及 .github/workflows 的推送"
        "会被 GitHub 拒绝。请用含 workflow 权限的令牌重新绑定仓库 Bot（经典 PAT 勾选 "
        "workflow；细粒度 PAT 勾选 Workflows: Read and write）后再执行该任务。"),
    "global_bot": (
        "平台全局 Bot 凭据缺少 workflow 权限：涉及 .github/workflows 的推送会被 GitHub "
        "拒绝。请管理员在平台配置里换成含 workflow 权限的 Bot 令牌（经典 PAT 勾选 "
        "workflow；细粒度 PAT 勾选 Workflows: Read and write）后再执行该任务。"),
    "login_channel": (
        "当前只走 GitHub 登录授权推送，而登录渠道申请的 scope 未含 workflow：涉及 "
        ".github/workflows 的推送会被 GitHub 拒绝。请管理员把登录渠道 scope 加上 "
        "workflow，用户重新授权一次；或改绑含 workflow 权限的 GitHub PAT。"),
}


_GLOBAL_BOT_WORKFLOWS_META = "global_bot_{provider}_workflows_write"


def _login_channel_scope(provider: str) -> str:
    try:
        from src.domains.mgmt.auth.providers import get_provider as _gp
        return str(((_gp(provider) or {}).get("scope")) or "")
    except Exception:
        return ""


def _login_channel_scope_has(provider: str, name: str) -> "bool | None":
    scopes = _login_channel_scope(provider)
    if not scopes.strip():
        return None
    parts = {p for p in __import__("re").split(r"[,\s]+", scopes) if p}
    return name in parts


def _has_user_pat(user_id: str, provider: str) -> bool:
    try:
        from src.kernel.ports import tokens as _tokens
        return bool(_tokens.get_credential(str(user_id), provider, kind="pat"))
    except Exception:
        return False


def _repo_bot_workflows_write(repo_key: str) -> "bool | None":
    try:
        from src.domains.insight.public import repo_credential_value as _rcv
        raw = str(_rcv(repo_key, "workflows_write") or "").strip().lower()
    except Exception:
        return None
    return True if raw == "true" else (False if raw == "false" else None)


def _global_bot_workflows_write(provider: str) -> "bool | None":
    try:
        from src.domains.mgmt.user.db import get_meta_value
        raw = str(get_meta_value(_GLOBAL_BOT_WORKFLOWS_META.format(provider=provider)) or "")
    except Exception:
        return None
    raw = raw.strip().lower()
    return True if raw == "true" else (False if raw == "false" else None)


def push_workflows_capability(repo_key: str) -> dict:
    provider = ""
    try:
        from src.kernel.repo_key import parse_repo_key
        provider = parse_repo_key(repo_key or "")[0] or ""
    except Exception:
        provider = ""
    level = ""
    try:
        from src.kernel.token_resolver import resolve_exec_token
        level = str(getattr(resolve_exec_token(repo_key), "level", "") or "")
    except Exception:
        level = ""
    if level in ("rc_bot", "repo_bot"):
        return {"capability": _repo_bot_workflows_write(repo_key), "source": "repo_bot"}
    if level == "global_bot":
        return {"capability": _global_bot_workflows_write(provider), "source": "global_bot"}
    user_id = ""
    try:
        from src.kernel.ports import tokens as _tokens
        user_id = str(_tokens.get_host_user_id(repo_key) or "")
    except Exception:
        user_id = ""
    if user_id not in ("", "0") and provider:
        capability = credential_workflows_write(user_id, provider)
        if capability is not None:
            return {"capability": capability, "source": "pat"}
        
        
        
        
        if _has_user_pat(user_id, provider):
            return {"capability": None, "source": "pat"}
    
    
    
    
    if provider and workflows_probe_supported(provider):
        has = _login_channel_scope_has(provider, "workflow")
        if has is False:
            return {"capability": False, "source": "login_channel"}
        if has is True:
            
            
            return {"capability": None, "source": "login_channel"}
    if user_id in ("", "0"):
        return {"capability": None, "source": ""}
    return {"capability": None, "source": "pat"}


def repo_requires_workflow_write(repo_key: str) -> bool:
    if not repo_key:
        return False
    try:
        from src.domains.insight.public import repo_credential_value as _rcv
        raw = str(_rcv(repo_key, WORKFLOW_REQUIREMENT_CRED_TYPE) or "").strip().lower()
    except Exception:  
        return False
    return raw == "true"


def set_repo_requires_workflow_write(repo_key: str, required: "bool | None") -> bool:
    if not repo_key:
        return False
    try:
        from datetime import datetime, timezone
        from src.domains.insight.public import (
            delete_repo_credential_value as _rc_del,
            upsert_repo_credential_value as _rc_upsert,
        )
    except Exception as e:  
        log.warning(f"set_repo_requires_workflow_write: port unavailable: {e}")
        return False
    try:
        if required is None or required is False:
            _rc_del(repo_key, WORKFLOW_REQUIREMENT_CRED_TYPE)
        else:
            _rc_upsert(repo_key, WORKFLOW_REQUIREMENT_CRED_TYPE, "true",
                       datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        return True
    except Exception as e:  
        log.warning(f"set_repo_requires_workflow_write failed {repo_key}: {e}")
        return False








_USER_CREDENTIAL_SOURCES = ("owner_user", "session_user", "user")


def workflows_capability_for_credential(repo_key: str, provider: str,
                                        credential_source: str = "",
                                        user_id: str = "") -> dict:
    source = str(credential_source or "").strip()
    p = str(provider or "").strip().lower()
    if not repo_key:
        return {"capability": None, "source": source,
                "capability_key": WORKFLOW_CAPABILITY_KEY}
    if source == "bot":
        
        cap = _repo_bot_workflows_write(repo_key)
        if cap is None and p:
            cap = _global_bot_workflows_write(p)
        return {"capability": cap, "source": "bot" if cap is not None else "repo_bot",
                "capability_key": WORKFLOW_CAPABILITY_KEY}
    if source in _USER_CREDENTIAL_SOURCES or source == "pat":
        uid = str(user_id or "").strip()
        if source != "session_user" or not uid:
            
            
            try:
                from src.kernel.ports import tokens as _tokens
                uid = str(_tokens.get_host_user_id(repo_key) or "")
            except Exception:  
                uid = ""
        if uid in ("", "0") or not p:
            return {"capability": None, "source": source or "pat",
                    "capability_key": WORKFLOW_CAPABILITY_KEY}
        return {"capability": credential_workflows_write(uid, p),
                "source": "pat",
                "capability_key": WORKFLOW_CAPABILITY_KEY}
    
    return {"capability": None, "source": source or "unknown",
            "capability_key": WORKFLOW_CAPABILITY_KEY}


def workflow_probe_token(repo_key: str) -> str:
    try:
        from src.kernel.token_resolver import resolve_exec_token
        res = resolve_exec_token(repo_key or "")
        return str(getattr(res, "token", "") or "")
    except Exception as e:  
        log.debug(f"workflow_probe_token failed {repo_key}: {e}")
        return ""


def workflows_capability_blocker(user_id, provider: str,
                                 task_requires_workflows: bool = False,
                                 repo_key: str = "") -> str:
    if not task_requires_workflows:
        return ""
    source = "pat"
    capability = credential_workflows_write(user_id, provider)
    if repo_key:
        got = push_workflows_capability(repo_key)
        capability = got.get("capability")
        source = got.get("source") or ""
    if capability is not False:
        return ""
    return _WORKFLOWS_BLOCKER_TEXTS.get(source) or _WORKFLOWS_BLOCKER_TEXTS["pat"]


def probe_github_repo_create(api_token: str, owner: str = "", private: bool = True
                             ) -> "tuple[bool | None, str]":
    if not api_token:
        return False, "未配置 GitHub Token"
    scopes = _github_token_scopes(api_token)
    if scopes is not None:
        if "repo" in scopes:
            return True, ""
        if "public_repo" in scopes and not private:
            return True, ""
        return False, (
            "当前 GitHub 经典 PAT 缺少建仓权限：私有仓库需要 repo scope，"
            "公开仓库至少需要 public_repo scope。请更新 Token 后重试"
        )

    login = get_user_github_login(api_token)
    target = (owner or "").strip()
    if target and login and target.lower() == login.lower():
        target = ""
    endpoint = (
        f"{_GITHUB_API_BASE}/orgs/{urllib.parse.quote(target, safe='')}/repos"
        if target else f"{_GITHUB_API_BASE}/user/repos"
    )
    try:
        
        _github_req("POST", endpoint, api_token,
                    {"name": "invalid repo name with spaces", "private": True,
                     "auto_init": False})
    except RuntimeError as e:
        msg = str(e)
        if "403" in msg:
            return False, (
                "当前 GitHub 凭据没有创建仓库权限：细粒度 PAT 需 "
                "Repository creation（或 Administration）Read and write，"
                "且 Repository access 选 All repositories；经典 PAT 需 repo scope。"
                "请更新 Token 后重试，或先在 GitHub 手动建仓再关联"
            )
        if "422" in msg:
            return True, ""
        return None, f"GitHub 权限探测失败（不阻断创建）：{msg[:160]}"
    return None, "GitHub 权限探测未得到预期拒绝（不阻断创建）"



_REPO_CREATE_PROBES = {}
_REPO_CREATE_PROBES["github"] = "probe_github_repo_create"


def probe_repo_create(provider: str, api_token: str, owner: str = "",
                      private: bool = True) -> "tuple[bool | None, str]":
    name = _REPO_CREATE_PROBES.get(str(provider or "").strip().lower())
    fn = globals().get(name) if name else None
    if fn is None:
        return None, ""
    return fn(api_token, owner=owner, private=private)


def get_user_github_login_status(api_token: str) -> tuple[str, int]:
    if not api_token:
        return "", -1
    try:
        data = _github_req("GET", f"{_GITHUB_API_BASE}/user", api_token)
        login = data.get("login", "") or ""
        log.info(f"get_user_github_login: ok (login={login})")
        return login, 0
    except UpstreamAPIError as e:
        log.warning(f"get_user_github_login failed (status={e.status_code}): {e.message[:120]}")
        return "", e.status_code
    except RuntimeError as e:
        log.warning(f"get_user_github_login failed: {e}")
        return "", -1

def get_user_github_login(api_token: str) -> str:
    login, _status = get_user_github_login_status(api_token)
    return login

def get_github_repo_permissions(api_token: str, owner: str, repo: str) -> dict | None:
    if not api_token:
        return None
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}"
    try:
        data = _github_req("GET", url, api_token)
        return data.get("permissions") or {}
    except RuntimeError as e:
        log.warning(f"get_github_repo_permissions failed: {e}")
        return None


def normalize_owner_type(owner_type: str) -> str:
    """规范仓库所有者类型为 User / Organization；未知返回空串（委托平台卡层唯一实现）。"""
    from src.domains.runtime.public import normalize_owner_type as _normalize
    return _normalize(owner_type)


def normalize_github_owner_type(owner_type: str) -> str:
    """兼容入口：GitHub owner.type 规范为 User / Organization；未知返回空串。"""
    return normalize_owner_type(owner_type)


def get_github_repo_owner_type_status(api_token: str, owner: str, repo: str) -> dict:
    """读取 GitHub 仓库 owner.type；失败返回结构化结果，调用方不得静默按组织仓处理。"""
    out = {"owner_type": "", "ok": False, "status": 0, "error": ""}
    if not api_token:
        out["error"] = "missing_credential"
        return out
    if not owner or not repo:
        out["error"] = "missing_repo"
        return out
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}"
    try:
        data = _github_req("GET", url, api_token)
    except Exception as e:
        code = _extract_http_code(e)
        out.update(status=code or 0, error=f"owner_type_probe_failed:{type(e).__name__}")
        log.warning(f"get_github_repo_owner_type failed (HTTP {code or 0}): {type(e).__name__}")
        return out
    if not isinstance(data, dict):
        out["error"] = "owner_type_probe_invalid_response"
        return out
    _owner_type = normalize_github_owner_type(
        str((data.get("owner") or {}).get("type") or ""))
    if not _owner_type:
        out["error"] = "owner_type_missing"
        return out
    out.update(owner_type=_owner_type, ok=True, status=200, error="")
    return out


def get_github_repo_owner_type(api_token: str, owner: str, repo: str) -> str:
    """兼容入口：只返回 owner.type；需要失败状态请用 get_github_repo_owner_type_status。"""
    return str(get_github_repo_owner_type_status(api_token, owner, repo).get("owner_type") or "")

def add_github_collaborator(api_token: str, owner: str, repo: str, username: str, permission: str = "maintain") -> tuple[bool, str]:
    """将用户添加为 GitHub 仓库协作者；Agent 身份要求 maintain 及以上。"""

    if not username or not api_token:
        return False, "Token 或用户名缺失"
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _github_req("PUT", url, api_token, {"permission": permission})
        return True, ""
    except Exception as e:
        code = _extract_http_code(e)
        upstream = str(getattr(e, "message", "") or e)
        detail = (f"GitHub API 邀请失败（HTTP {code}）: {upstream}" if code
                  else f"GitHub API 邀请失败: {upstream}")
        log.warning(f"add_github_collaborator failed (HTTP {code or 0}): {type(e).__name__}")
        return False, InviteFailureDetail(detail, status_code=code)

def accept_github_invite(api_token: str, owner: str, repo: str) -> bool:
    if not api_token:
        return False
    try:
        invites = _github_req("GET", f"{_GITHUB_API_BASE}/user/repository_invitations?per_page=50", api_token)
        if not isinstance(invites, list):
            return False
        target = f"{owner}/{repo}".lower()
        for inv in invites:
            inv_repo = (inv.get("repository") or {}).get("full_name", "").lower()
            if inv_repo == target:
                inv_id = inv.get("id")
                if inv_id:
                    _github_req("PATCH", f"{_GITHUB_API_BASE}/user/repository_invitations/{inv_id}", api_token, {})
                    log.info(f"accept_github_invite: accepted {target} (id={inv_id})")
                    return True
        log.info(f"accept_github_invite: no matching invite for {target} (total={len(invites)})")
        return False
    except RuntimeError as e:
        log.warning(f"accept_github_invite failed: {e}")
        return False

def get_github_collaborator_permission_status(api_token: str, owner: str, repo: str,
                                              username: str) -> dict:
    if not username or not api_token:
        return {"status": 0, "role": ""}
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}/permission"
    try:
        data = _github_req("GET", url, api_token)
        role = (data.get("role_name") or data.get("permission") or "")
        return {"status": 200, "role": str(role)}
    except RuntimeError as e:
        log.warning(f"get_github_collaborator_permission failed: {e}")
        return {"status": _extract_http_code(e) or 0, "role": ""}


def get_github_collaborator_permission(api_token: str, owner: str, repo: str, username: str) -> str:
    return get_github_collaborator_permission_status(api_token, owner, repo, username)["role"]

def check_github_is_collaborator(api_token: str, owner: str, repo: str, username: str) -> bool:
    if not username or not api_token:
        return False
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{urllib.parse.quote(repo, safe='')}/collaborators/{urllib.parse.quote(username, safe='')}"
    try:
        _github_req("GET", url, api_token)
        return True  
    except RuntimeError as e:
        if "404" in str(e):
            return False  
        
        if "204" in str(e) or "No Content" in str(e):
            return True
        log.warning(f"check_github_is_collaborator failed: {e}")
        return False

def create_github_repo(api_token: str, name: str, description: str = "", private: bool = False,
                       owner: str = "", path: str = "", auto_init: bool = False,
                       default_branch: str = "") -> dict:
    if not api_token:
        raise RuntimeError("GitHub API Token 未配置")
    owner = (owner or "").strip()
    target_branch = (default_branch or "").strip()
    
    
    
    if owner and get_user_github_login(api_token).strip().lower() == owner.lower():
        owner = ""
    
    
    if target_branch and target_branch != "main":
        auto_init = True
    body = {
        "name": name,
        "description": description,
        "private": bool(private),
        "auto_init": bool(auto_init),
    }
    endpoint = (f"{_GITHUB_API_BASE}/orgs/{urllib.parse.quote(owner, safe='')}/repos"
                if owner else f"{_GITHUB_API_BASE}/user/repos")
    try:
        result = _github_req("POST", endpoint, api_token, body)
    except RuntimeError as e:
        if "403" in str(e) and "Resource not accessible by integration" in str(e):
            
            _hint = _github_check_installation(api_token)
            raise RuntimeError(_hint) from e
        if "403" in str(e) and "Resource not accessible by personal access token" in str(e):
            
            raise RuntimeError(
                "当前 GitHub 凭据是细粒度 PAT，缺少创建仓库权限（需 Administration: Write；"
                "在组织下建仓还需为该组织授权）。请到设置页更新 GitHub Token 后重试；"
                "或先在 GitHub 手动创建仓库，再用组织页「添加关联仓库」绑定"
            ) from e
        raise
    full_name = result.get("full_name", "")
    if not full_name:
        raise RuntimeError(f"创建仓库成功但未返回仓库信息: {json.dumps(result, ensure_ascii=False)[:200]}")
    if target_branch and target_branch != "main":
        initial_branch = str(result.get("default_branch") or "main").strip() or "main"
        if initial_branch != target_branch:
            _owner, _repo = full_name.split("/", 1) if "/" in full_name else (owner, name)
            try:
                _repo_url = (f"{_GITHUB_API_BASE}/repos/"
                             f"{urllib.parse.quote(_owner, safe='')}/"
                             f"{urllib.parse.quote(_repo, safe='')}")
                _github_req(
                    "POST",
                    f"{_repo_url}/branches/"
                    f"{urllib.parse.quote(initial_branch, safe='')}/rename",
                    api_token,
                    {"new_name": target_branch},
                )
                
                _github_req("PATCH", _repo_url, api_token,
                            {"default_branch": target_branch})
                result["default_branch"] = target_branch
                log.info(
                    f"create_github_repo: default branch {initial_branch} -> "
                    f"{target_branch} for {full_name}")
            except Exception as exc:  
                log.warning(
                    f"create_github_repo: rename default branch failed "
                    f"{full_name} {initial_branch}->{target_branch}: {exc}")
    return result

def credential_workflows_write(user_id: str, provider: str) -> "bool | None":
    from src.kernel.token_resolver import credential_workflows_write as _cww
    return _cww(user_id, provider)

def _host_of_url(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""

def _webhook_path_from_card(provider: str, fallback: str) -> str:
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider)
        if card is not None:
            return card.webhook_path
    except Exception:
        pass
    return fallback

def resolve_bot_username(provider: str) -> str:
    from src.domains.mgmt.user.db import _platform_bot_username

    _plat_name = _platform_bot_username(provider)
    if _plat_name:
        return _plat_name
    if provider not in _KNOWN_VCS_PROVIDERS():
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：无 bot 身份来源且未配置平台卡。"
            f"请在平台卡（src/vcs/platform_card）中配置该平台（含 bot_username）后重试"
        )
    return _card_bot_username(provider)

def _KNOWN_VCS_PROVIDERS():
    from src.domains.platform.public import known_providers
    return known_providers()

def _card_bot_username(provider: str) -> str:
    from src.domains.mgmt.user.db import _card_bot_username as _impl
    return _impl(provider)

"""GitCode 存量实现模块——平台通用能力请走 src/token_resolver 适配器端口。

D105-17 治理定位：本模块只承载 GitCode 存量 API 实现（v5 家族请求、邀请制
协作、webhook 增删查）与 GitHub 专属方言函数（github webhook 函数指针表）。
跨平台通用能力（建仓/列仓/权限/webhook 端口）一律走 src/token_resolver 的
VCSProvider 适配器端口（create_provider 工厂分派）。未知/未配卡平台
fail-closed：不再静默回退 gitcode（_host_of_url / resolve_bot_username /
get_hosting_provider_config / push_template 目标卡均为显式报错或卡派生）。
"""




_TEMPLATE_SOURCE_DOWNLOADERS = {
    "github": lambda source_repo, workdir, tmp, token: _download_and_extract_tarball(
        f"https://api.github.com/repos/{source_repo}/tarball", workdir, tmp,
        headers=({"Authorization": f"token {os.environ.get('GITHUB_TOKEN', '')}"}
                 if os.environ.get("GITHUB_TOKEN") else {})),
    "gitcode": _download_gitcode_tarball,
}


_TEMPLATE_SOURCE_DEFAULT_REF = "main"


def _download_card_archive(card, source_repo: str, workdir: str, tmp: str,
                           token: str, ref: str = "") -> None:
    base = (getattr(card, "download_base", "") or "").rstrip("/")
    if not base:
        raise RuntimeError(
            f"模板源平台 '{card.provider}' 的平台卡未声明 download_base："
            "无法下载模板源归档（改为在 configs/platforms/<provider>.json "
            "配置 download_base，或改用 source='local'/有下载器实现的源平台）")
    _ref = ref or _TEMPLATE_SOURCE_DEFAULT_REF
    _path = (source_repo or "").strip().strip("/")
    _owner, _, _repo = _path.partition("/")
    if not _owner or not _repo:
        raise RuntimeError(f"模板源仓库标识非法（需 owner/repo）: {source_repo!r}")
    if getattr(card, "dialect", "") == "gitlab":
        url = f"{base}/{_owner}/{_repo}/-/archive/{_ref}/{_repo}-{_ref}.tar.gz"
    else:
        url = f"{base}/{_owner}/{_repo}/archive/refs/heads/{_ref}.tar.gz"
    headers: dict = {}
    if token:
        if getattr(card, "api_auth", "") == "private_token":
            headers = {"PRIVATE-TOKEN": token}
        else:
            headers = {"Authorization": f"Bearer {token}"}
    _download_and_extract_tarball(url, workdir, tmp, headers=headers or None)


def _template_source_downloader(source_platform: str, ref: str = ""):
    _impl = _TEMPLATE_SOURCE_DOWNLOADERS.get(source_platform)
    if _impl is not None:
        return _impl
    from src.domains.runtime.public import get_platform_card
    card = get_platform_card(source_platform)
    if card is None:
        raise ValueError(
            f"模板源平台 '{source_platform}' 无平台卡：无法派生模板下载方式。"
            "请在 configs/platforms/ 配置该平台卡（含 download_base）后重试")
    return lambda source_repo, workdir, tmp, token: _download_card_archive(
        card, source_repo, workdir, tmp, token, ref=ref)








_COLLAB_FUNC_NAMES = {
    "github_web": ("add_github_collaborator", "remove_github_collaborator"),
    "gitee_v5": ("add_collaborator", "remove_collaborator"),
    "gitee_generic": ("add_gitee_collaborator", "remove_gitee_collaborator"),
    "gitlab_v4": ("add_gitlab_collaborator", "remove_gitlab_collaborator"),
}


def _collab_family(provider: str) -> str:
    try:
        from src.domains.mgmt.vcs import create_provider
        _ad = create_provider(provider)
        _fam = str(getattr(_ad, "collaborator_family", "") or "")
        if _fam:
            return _fam
    except Exception as e:
        log.warning(f"collaborator family resolve failed provider={provider}: {e}")
    return _dialect_of(provider)


def get_collaborator_funcs(provider: str):
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider)
    if _pc is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生协作者能力。")
    _wd = getattr(_pc, "webhook_dialect", "") or ""
    _key = _collab_family(provider)
    _names = _COLLAB_FUNC_NAMES.get(_key)
    if _names is None:
        raise ValueError(
            f"平台 '{provider}' 协作者形态未支持（webhook_dialect={_wd!r}, family={_key!r}）："
            f"请声明已实现的方言（{'/'.join(_COLLAB_FUNC_NAMES)}）")
    return tuple(globals()[n] for n in _names)


# ── bot 权限判定 / 邀请接受家族（B 批续，2026-11-13）：与协作者家族同轴分派 ──
def _repair_throttle_seconds() -> float:
    try:
        return max(0.0, float(str(os.environ.get(
            "GRAPE_IDENTITY_REPAIR_THROTTLE_SECONDS", "") or "0.0").strip()))
    except (TypeError, ValueError):
        return 0.0


_BOT_MAINTAINER_ACCESS_LEVEL = 40
_BOT_AGENT_WRITE_ROLES = ("push", "maintain", "admin")
_BOT_AGENT_WRITE_ACCESS_LEVEL = 30
_BOT_WRITE_PERMISSION_VALUES = (
    "write", "push", "maintain", "maintainer", "admin", "owner", "developer")


def _gh_bot_is_maintainer(bot_token: str, owner: str, repo: str,
                          bot_username: str = "", owner_type: str = "",
                          provider: str = "") -> bool:
    roles = maintainer_roles_for(provider or "github", owner_type)
    if not roles:
        return False
    _perm = get_github_repo_permissions(bot_token, owner, repo)
    return bool(_perm and any(_perm.get(k) for k in roles))


def _gc_bot_is_maintainer(bot_token: str, owner: str, repo: str,
                          bot_username: str = "", owner_type: str = "",
                          provider: str = "") -> bool:
    perm = get_member_permission(bot_token, owner, repo, bot_username)
    try:
        return bool(perm and int(perm.get("access_level") or 0) >= _BOT_MAINTAINER_ACCESS_LEVEL)
    except (TypeError, ValueError):
        return False


def _gl_bot_is_maintainer(bot_token: str, owner: str, repo: str,
                          bot_username: str = "", owner_type: str = "",
                          provider: str = "") -> bool:
    try:
        from src.domains.mgmt.vcs import create_provider
        res = create_provider("gitlab").get_collaborator_permission(
            bot_token, owner, repo, bot_username)
    except Exception:
        return False
    if not isinstance(res, dict):
        return False
    try:
        return int(res.get("access_level") or 0) >= _BOT_MAINTAINER_ACCESS_LEVEL
    except (TypeError, ValueError):
        return False


_BOT_MAINTAINER_NAMES = {
    "github_web": "_gh_bot_is_maintainer",
    "gitee_v5": "_gc_bot_is_maintainer",
    "gitlab_v4": "_gl_bot_is_maintainer",
}



_REPO_TOKEN_GETTERS = {
    
    
    
    
    
    "github": {
        "bot": ("src.domains.mgmt.user.db", "get_github_token"),
        "user": ("src.api.deps", "get_user_github_token_with_refresh"),
        "use_provider_key": True,
    },
    "gitcode": {
        "bot": ("src.domains.mgmt.user.db", "get_gitcode_token"),
        "user": ("src.api.deps", "get_user_token_with_refresh"),
        "use_provider_key": False,
    },
}
_ACCEPT_NAMES = {
    "github_web": "accept_github_invite",
    "gitee_v5": "accept_invite_for_repo",
    "gitee_generic": "accept_gitee_invite",
    "gitlab_v4": "accept_gitlab_invite",
}


def _wrap_vcs_add_collaborator(provider: str, api_token, owner, repo,
                               username, permission) -> tuple[bool, str]:
    from src.domains.mgmt.vcs import create_provider
    _prov = create_provider(provider)
    _res = _prov.add_collaborator(api_token, owner, repo, username, permission)
    ok, detail = _res if isinstance(_res, tuple) else (bool(_res), "")
    if ok:
        return True, ""
    return False, InviteFailureDetail(
        str(detail or getattr(_prov, "last_add_error", "") or ""),
        status_code=int(getattr(_prov, "last_add_status", 0) or 0))


def add_gitee_collaborator(api_token, owner, repo, username, permission="maintainer") -> tuple[bool, str]:
    return _wrap_vcs_add_collaborator(
        "gitee", api_token, owner, repo, username, permission)


def remove_gitee_collaborator(api_token, owner, repo, username):
    from src.domains.mgmt.vcs import create_provider
    return create_provider("gitee").remove_collaborator(api_token, owner, repo, username)


def accept_gitee_invite(bot_token, owner, repo):
    from src.domains.mgmt.vcs import create_provider
    return create_provider("gitee").accept_collaborator_invite(
        bot_token, owner, repo)


def add_gitlab_collaborator(api_token, owner, repo, username, permission="maintainer") -> tuple[bool, str]:
    return _wrap_vcs_add_collaborator(
        "gitlab", api_token, owner, repo, username, permission)


def remove_gitlab_collaborator(api_token, owner, repo, username):
    from src.domains.mgmt.vcs import create_provider
    return create_provider("gitlab").remove_collaborator(api_token, owner, repo, username)


def accept_gitlab_invite(bot_token, owner, repo):
    from src.domains.mgmt.vcs import create_provider
    return create_provider("gitlab").accept_collaborator_invite(
        bot_token, owner, repo)


def _dialect_of(provider: str) -> str:
    from src.domains.runtime.public import get_platform_card
    _pc = get_platform_card(provider)
    if _pc is None:
        raise ValueError(
            f"未知 VCS 平台 '{provider}'：未配置平台卡，无法派生协作者能力。")
    return getattr(_pc, "webhook_dialect", "") or ""


def resolve_dialect(provider: str) -> str:
    """公开查询平台卡派生的 webhook dialect；跨模块调用请走此入口。"""
    return _dialect_of(provider)


def repo_token_getters(provider: str) -> dict:
    return dict(_REPO_TOKEN_GETTERS.get(provider, {}))


def bot_is_maintainer(provider: str, bot_token: str, owner: str, repo: str,
                      bot_username: str = "", owner_type: str = "") -> bool:
    roles = maintainer_roles_for(provider, owner_type)
    if _collab_family(provider) == "gitee_generic":
        perm = vcs_user_permission(provider, bot_token, owner, repo, bot_username,
                                   owner_type=owner_type)
        if not isinstance(perm, dict):
            return False
        try:
            level = int(perm.get("access_level") or 0)
        except (TypeError, ValueError):
            level = 0
        role = str(perm.get("role") or "").lower()
        return bool(perm.get("is_maintainer")) \
            or level >= _BOT_MAINTAINER_ACCESS_LEVEL \
            or role in roles
    _wd = _dialect_of(provider)
    _name = _BOT_MAINTAINER_NAMES.get(_wd)
    if _name is None:
        raise ValueError(f"平台 '{provider}' bot 权限判定未支持（webhook_dialect={_wd!r}）")
    return globals()[_name](bot_token, owner, repo, bot_username,
                            owner_type=owner_type, provider=provider)


def maintainer_roles_for(provider: str, owner_type: str = "") -> tuple[str, ...]:
    """按平台卡能力位返回维护者门槛认可的权限值集合。

    - 平台卡有 maintainer_roles_by_owner_type：owner_type 已知时取对应集合；
      为空时回退默认 maintainer_roles（少数不带 owner_type 的存量探针仍需工作）。
    - 其他平台回退平台卡 maintainer_roles（默认 admin/maintain/maintainer）。
    未知 owner_type/未声明集合返回空集合（不静默放宽门槛）。
    """
    from src.domains.runtime.public import get_platform_card
    _card = get_platform_card(provider)
    if _card is None:
        return ()
    _by_type = dict(getattr(_card, "maintainer_roles_by_owner_type", {}) or {})
    _normalized = normalize_owner_type(owner_type)
    if _by_type and _normalized:
        _raw = _by_type.get(_normalized)
        if _raw is None:
            return ()
        _roles = _raw if isinstance(_raw, (list, tuple, set)) else (_raw,)
    elif _by_type and str(owner_type or "").strip():
        # 明确传入了无法识别的归属类型：fail-closed，不回退默认门槛
        return ()
    else:
        _roles = getattr(_card, "maintainer_roles", ())
        if not isinstance(_roles, (list, tuple, set)):
            _roles = (_roles,)
    return tuple(dict.fromkeys(
        str(role or "").strip().lower() for role in _roles
        if str(role or "").strip()))


def invite_permission_for(provider: str, owner_type: str = "") -> str:
    """按平台卡声明返回邀请协作者的 permission 值。

    平台差异（默认 permission 与按所有者类型的 permission）由平台卡声明，
    调用方不按 provider/dialect 写分支；需要 owner_type 的平台若类型未知则拒绝
    默认权限，由调用方按可重试错误处理。
    """
    from src.domains.runtime.public import get_platform_card
    _card = get_platform_card(provider)
    if _card is None:
        raise ValueError(f"未知 VCS 平台 '{provider}'：未配置平台卡，无法确定邀请权限。")
    _by_type = dict(getattr(_card, "invite_permission_by_owner_type", {}) or {})
    if _by_type:
        _ot = normalize_owner_type(owner_type)
        if not _ot:
            raise ValueError(f"{_card.name} 仓库归属类型未知，拒绝默认邀请权限")
        if _ot not in _by_type:
            raise ValueError(f"{_card.name} 未声明归属类型 {_ot!r} 的邀请权限")
        return str(_by_type[_ot])
    return str(getattr(_card, "invite_permission", "") or "maintain")


def vcs_user_login(provider: str, token: str) -> str:
    from src.domains.mgmt.vcs import create_provider
    info = create_provider(provider).verify_token(token)
    if not isinstance(info, dict):
        return ""
    
    return str(info.get("login") or info.get("username") or "")


def credential_username_mismatch_detail(repo_key: str, provider: str,
                                        detail: str = "") -> dict:
    from src.kernel.credential_errors import credential_error_detail

    out = credential_error_detail("CREDENTIAL_USERNAME_MISMATCH", provider)
    out["repo_key"] = repo_key
    if detail:
        out["message"] += f"（{detail}）"
    return out


def repo_bot_clone_username_required(repo_key: str, provider: str,
                                     bot_username: str) -> bool:
    if bot_username:
        return False
    try:
        from src.domains.runtime import public as _runtime_public

        return _runtime_public.clone_auth(provider) == "basic_password"
    except Exception:  
        return False



def vcs_token_login_status(provider: str, token: str) -> dict:
    _prov = (provider or "").strip().lower()
    from src.domains.mgmt.vcs import resolve_provider
    adapter = resolve_provider(_prov)
    if adapter is None:
        
        
        return {"status": 0, "login": ""}
    try:
        return adapter.token_login_status(token)
    except Exception as e:
        return {"status": _extract_http_code(e) or 0, "login": ""}


def _token_login_status_github(token: str) -> dict:
    try:
        data = _github_req("GET", "https://api.github.com/user", token)
    except Exception as e:
        return {"status": _extract_http_code(e) or 0, "login": ""}
    return {"status": 200, "login": str((data or {}).get("login") or "")}


def _token_login_status_gitcode(token: str) -> dict:
    try:
        data = _req("GET", f"{API_BASE}/user", token)
    except Exception as e:
        return {"status": _extract_http_code(e) or 0, "login": ""}
    return {"status": 200, "login": str((data or {}).get("login") or "")}


_GITHUB_ROLE_WRITE_DIALECTS = frozenset({"github_web"})


def _agent_write_from_permission(dialect: str, data, role: str = "",
                                   access_level: int = 0) -> bool:
    perm = str(data.get("permission") or role or "").strip().lower() if isinstance(data, dict) else ""
    perms = (data.get("permissions") or {}) if isinstance(data, dict) else {}
    if dialect in _GITHUB_ROLE_WRITE_DIALECTS:
        if role in _BOT_AGENT_WRITE_ROLES or perm in _BOT_AGENT_WRITE_ROLES:
            return True
        return isinstance(perms, dict) and any(
            bool(perms.get(k)) for k in _BOT_AGENT_WRITE_ROLES)
    if access_level >= _BOT_AGENT_WRITE_ACCESS_LEVEL:
        return True
    if perm in _BOT_WRITE_PERMISSION_VALUES or role in _BOT_WRITE_PERMISSION_VALUES:
        return True
    return isinstance(perms, dict) and any(
        bool(perms.get(k)) for k in _BOT_AGENT_WRITE_ROLES)


def vcs_user_permission_status(provider: str, token: str, owner: str, repo: str,
                               login: str, owner_type: str = "") -> dict:
    """归一化某用户权限 **并保留三态**：``{"state", "is_maintainer", "is_writer", "role", "access_level"}``。

    state：
    - ``ok``     上游 200，权限数据有效；
    - ``denied`` 上游明确 401/403/404（离仓、令牌失效、仓库不可见）；
    - ``unknown`` 网络错误/无限流状态/方言不支持——瞬时故障，调用方不得据此删凭据。
    """
    # 复审 Finding-2：权限探针**只对 provider=gitcode / github 成立**。
    # gitee 与 gitcode 共用 gitee_v5 方言，但 get_member_permission_status 固定打 GitCode 的
    # API_BASE——拿 gitee 令牌去问 GitCode 必然 401/404，会把有效凭据判 denied 后误删；
    # 其它方言（gitlab 等）同理没有探针。因此按 **provider** 白名单，未支持的一律 unknown（保守不删）。
    _prov = (provider or "").strip().lower()
    from src.domains.mgmt.vcs import capabilities as _vcs_caps
    if not _vcs_caps.can_probe_permission(_prov):
        return {"state": "unknown", "is_maintainer": False, "is_writer": False,
                "role": "", "access_level": 0}
    from src.domains.mgmt.vcs.factory import resolve_provider
    _adapter = resolve_provider(_prov)
    if _adapter is not None and getattr(_adapter, "permission_probe_returns_role_dict", False):
        try:
            res = _adapter.get_collaborator_permission(token, owner, repo, login)
        except Exception as e:  
            status = int(getattr(e, "status", 0) or getattr(e, "code", 0) or 0)
            if status in (401, 403, 404):
                return {"state": "denied", "is_maintainer": False, "is_writer": False,
                        "role": "", "access_level": 0}
            return {"state": "unknown", "is_maintainer": False, "is_writer": False,
                    "role": "", "access_level": 0}
        if not isinstance(res, dict):
            return {"state": "denied", "is_maintainer": False, "is_writer": False,
                    "role": "", "access_level": 0}
        role = str(res.get("role") or res.get("role_name") or "").lower()
        level = int(res.get("access_level") or 0)
        is_m = role in maintainer_roles_for(_prov, owner_type) \
            or level >= _BOT_MAINTAINER_ACCESS_LEVEL
        is_w = _agent_write_from_permission("gitlab_v4", res, role, level)
        return {"state": "ok", "is_maintainer": is_m, "is_writer": is_w,
                "role": role, "access_level": level}
    _wd = _dialect_of(provider)
    if _wd == "github_web":
        res = get_github_collaborator_permission_status(token, owner, repo, login)
        role = (res.get("role") or "").lower()
        if res.get("status") == 200:
            return {"state": "ok",
                    "is_maintainer": role in maintainer_roles_for(_prov, owner_type),
                    "is_writer": _agent_write_from_permission("github_web", {}, role, 0),
                    "role": role, "access_level": 0}
        if res.get("status") in (401, 403, 404):
            return {"state": "denied", "is_maintainer": False, "is_writer": False,
                    "role": "", "access_level": 0}
        return {"state": "unknown", "is_maintainer": False, "is_writer": False,
                "role": "", "access_level": 0}
    res = get_member_permission_status(token, owner, repo, login)
    data = res.get("data") or {}
    if res.get("status") == 200:
        try:
            lvl = int(data.get("access_level", 0) or 0)
        except (TypeError, ValueError):
            lvl = 0
        ok = lvl >= _BOT_MAINTAINER_ACCESS_LEVEL \
            or str(data.get("permission", "") or "").lower() == "admin"
        writer = _agent_write_from_permission("gitee_v5", data, "", lvl)
        return {"state": "ok", "is_maintainer": ok, "is_writer": writer,
                "role": str(data.get("role_name", "") or ""), "access_level": lvl}
    if res.get("status") in (401, 403, 404):
        return {"state": "denied", "is_maintainer": False, "is_writer": False,
                "role": "", "access_level": 0}
    return {"state": "unknown", "is_maintainer": False, "is_writer": False,
            "role": "", "access_level": 0}





# ── 仓库级 bot 凭据有效性校验 / 失效清理 ──────────────────────
# Agent 写门槛（评论/建 PR/推送/执行写回）与管理门槛（托管/repair/存量邀请/
# webhook）分开判定：validate_repo_bot_credential 只判 Agent 写可用性。


def _bot_cred_result(state: str, reason: str, http_code: int = 0,
                     permission=None) -> dict:
    return {"usable": state == "valid", "state": state, "reason": reason,
            "http_code": int(http_code or 0), "permission": permission or {}}


def validate_repo_bot_credential(provider: str, token: str, owner: str,
                                 repo: str, bot_username: str = "") -> dict:
    """校验仓库级 bot 是否仍具备 Agent 写权限。

    返回 ``{"usable": bool, "state": "valid"|"invalid"|"unknown",
    "reason": str, "http_code": int, "permission": dict}``。

    Agent 写门槛（管理门槛另由 bot_is_maintainer/ensure_bot_maintainer 复核）：
    - GitHub：permissions 含 push/maintain/admin（任一为 true）；
    - GitLab：access_level >= 30（Developer）或 permission 为写权限值；
    - Gitee/GitCode：access_level >= 30（Gitee admin=50/push=30/pull=20，
      GitCode 探测结果 30=Developer/40=Maintainer/50=Admin）或 permission 为写权限值；
    - 401/403/404：明确失效（令牌被吊销 / 机器人已离仓 / 仓库不可见）；
    - 429/5xx/网络异常：``unknown``——不作失效结论，避免误删有效凭据。
    """
    if not token:
        return _bot_cred_result("invalid", "credential_missing")
    username = str(bot_username or "").strip()
    if not username:
        try:
            from src.domains.mgmt.vcs import create_provider
            info = create_provider(provider).verify_token(token) or {}
            username = str(info.get("login") or info.get("username") or "") if isinstance(info, dict) else ""
        except Exception as e:  
            code = _extract_http_code(e)
            if code in (401, 403, 404):
                return _bot_cred_result("invalid", "credential_rejected", code)
            return _bot_cred_result("unknown", "identity_unverifiable", code)
        if not username:
            return _bot_cred_result("unknown", "identity_unverifiable")

    try:
        dialect = _dialect_of(provider)
    except Exception as e:  
        log.warning(f"validate_repo_bot_credential: unknown provider {provider}: {e}")
        return _bot_cred_result("unknown", "provider_unknown")

    if dialect == "github_web":
        try:
            import urllib.parse as _up
            data = _github_req(
                "GET",
                f"{_GITHUB_API_BASE}/repos/{_up.quote(owner, safe='')}/{_up.quote(repo, safe='')}",
                token)
        except Exception as e:  
            code = _extract_http_code(e)
            if code in (401, 403, 404):
                return _bot_cred_result("invalid", "credential_rejected", code)
            return _bot_cred_result("unknown", "upstream_unavailable", code)
        perms = (data.get("permissions") or {}) if isinstance(data, dict) else {}
        if _agent_write_from_permission("github_web", data or {}, "", 0):
            return _bot_cred_result("valid", "write_permission", permission=perms)
        return _bot_cred_result("invalid", "insufficient_permission", permission=perms)

    if dialect == "gitlab_v4":
        try:
            from src.domains.mgmt.vcs import create_provider
            perm = create_provider(provider).get_collaborator_permission(
                token, owner, repo, username)
        except Exception as e:  
            code = _extract_http_code(e)
            
            
            if code in (401, 403, 404):
                return _bot_cred_result("invalid", "credential_rejected", code)
            return _bot_cred_result("unknown", "upstream_unavailable", code)
        if not isinstance(perm, dict) or not perm:
            return _bot_cred_result("unknown", "permission_unverifiable")
        try:
            level = int(perm.get("access_level", 0) or 0)
        except (TypeError, ValueError):
            level = 0
        if _agent_write_from_permission("gitlab_v4", perm, "", level):
            return _bot_cred_result("valid", "write_permission", permission=perm)
        return _bot_cred_result("invalid", "insufficient_permission", permission=perm)

    
    try:
        from src.domains.runtime.public import get_platform_card
        card = get_platform_card(provider)
        base = (getattr(card, "api_base", "") or API_BASE).rstrip("/")
    except Exception:
        base = API_BASE
    import urllib.parse as _up
    url = (f"{base}/repos/{_up.quote(owner, safe='')}/{_up.quote(repo, safe='')}"
           f"/collaborators/{_up.quote(username, safe='')}/permission")
    try:
        data = _req("GET", url, token) or {}
    except _PermissionProbeError:
        return _bot_cred_result("unknown", "rate_limited", 429)
    except Exception as e:  
        code = _extract_http_code(e)
        if code in (401, 403, 404):
            return _bot_cred_result("invalid", "credential_rejected", code)
        return _bot_cred_result("unknown", "upstream_unavailable", code)
    if not isinstance(data, dict):
        return _bot_cred_result("unknown", "permission_unverifiable")
    try:
        level = int(data.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        level = 0
    if _agent_write_from_permission(dialect, data, "", level):
        return _bot_cred_result("valid", "write_permission", permission=data)
    return _bot_cred_result("invalid", "insufficient_permission", permission=data)


def revoke_bot_token_best_effort(provider: str, token: str) -> bool:
    if not token:
        return False
    try:
        from src.domains.mgmt.vcs import create_provider
        _revoke = getattr(create_provider(provider), "revoke_token", None)
        return bool(_revoke(token)) if callable(_revoke) else False
    except Exception as e:  
        log.warning(f"revoke_bot_token_best_effort failed provider={provider}: {e}")
        return False




from src.domains.mgmt import REPO_CRED_TYPES_ALL as _REPO_CRED_TYPES_ALL


def purge_repo_credential_types(repo_key: str, cred_types=_REPO_CRED_TYPES_ALL,
                                *, token: str = "", provider: str = "") -> dict:
    from src.kernel.repo_key import parse_repo_key, to_repo_key
    rk = to_repo_key(repo_key) or str(repo_key or "")
    prov = provider or (parse_repo_key(rk)[0] if rk else "")
    deleted: dict[str, int] = {}
    try:
        from src.domains.insight import public as _insight_public
        for ct in tuple(cred_types or ()):
            try:
                deleted[ct] = int(_insight_public.delete_repo_credential_value(rk, ct) or 0)
            except Exception as e:  
                log.warning(f"purge_repo_credential_types: delete {ct} failed "
                            f"repo={rk}: {e}")
    except Exception as e:  
        log.warning(f"purge_repo_credential_types: insight public unavailable "
                    f"repo={rk}: {e}")
    _revoked = revoke_bot_token_best_effort(prov, token) if token else False
    return {"repo_key": rk, "provider": prov, "deleted": deleted, "revoked": _revoked}


def invalidate_repo_bot_credentials(repo_key: str, provider: str = "",
                                    reason: str = "", token: str = "",
                                    *, cred_types=None, clear_webhook_columns: bool = True,
                                    clear_webhook_secret: bool = False,
                                    revoke_token: bool = True) -> dict:
    _ctypes = _REPO_CRED_TYPES_ALL if cred_types is None else tuple(cred_types or ())
    _purged = purge_repo_credential_types(
        repo_key, _ctypes, token=(token if revoke_token else ""), provider=provider)
    rk = _purged["repo_key"]
    prov = _purged["provider"]
    deleted = _purged["deleted"]
    _revoked = _purged["revoked"]

    try:
        import re as _re_col
        from src.domains.mgmt.user import db as _udb
        _db = _udb._mg_db
        _db_lock = _udb.db_lock
        _bot_col = ""
        _wh_col = ""
        try:
            from src.domains.mgmt.vcs import create_provider
            _prov_obj = create_provider(prov)
            _bot_col = _prov_obj.token_storage_field() or ""
            _wh_col = _prov_obj.webhook_token_field() or ""
        except Exception as e:
            log.warning(f"invalidate_repo_bot_credentials: resolve provider fields failed "
                        f"repo={rk} prov={prov}: {e}")
        _sets = ["bot_token_status=''"]
        if _bot_col and _re_col.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _bot_col):
            _sets.append(f"{_bot_col}=''")
        if clear_webhook_columns:
            
            
            if _wh_col and _re_col.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", _wh_col):
                _sets.append(f"{_wh_col}=''")
        if clear_webhook_secret:
            _sets.append("webhook_secret=''")
        with _db_lock:
            c = _db.cursor()
            c.execute(f"UPDATE managed_repos SET {', '.join(_sets)} WHERE repo_key=?", (rk,))
            _db.commit()
    except Exception as e:  
        try:
            _db.rollback()
        except Exception as rb_e:
            log.warning(f"invalidate_repo_bot_credentials: rollback failed repo={rk}: {rb_e}")
        log.warning(f"invalidate_repo_bot_credentials: clear legacy columns failed "
                    f"repo={rk}: {e}")

    try:
        from src.domains.mgmt.auth.audit import log_audit
        log_audit("repo_bot_credential_invalidated", detail={
            "repo_key": rk, "provider": prov, "reason": reason or "",
            "deleted": deleted, "token_revoked": _revoked,
            "cred_types": list(_ctypes),
            "webhook_columns_cleared": bool(clear_webhook_columns),
            "webhook_secret_cleared": bool(clear_webhook_secret),
        })
    except Exception as e:  
        log.warning(f"invalidate_repo_bot_credentials: audit failed repo={rk}: {e}")
    return {"repo_key": rk, "deleted": deleted, "revoked": _revoked}


def invalidate_stale_bot_credential(repo_key: str, provider: str = "",
                                    reason: str = "", token: str = "") -> dict:
    return invalidate_repo_bot_credentials(
        repo_key, provider, reason=reason, token=token,
        cred_types=("bot",), clear_webhook_columns=False, revoke_token=False)



def _perm_github_web(provider, token, owner, repo, login, owner_type=""):
    res = get_github_collaborator_permission_status(token, owner, repo, login) or {}
    status = int(res.get("status") or 0)
    if status == 200:
        role = str(res.get("role") or "").strip().lower()
        return {"is_maintainer": role in maintainer_roles_for(provider, owner_type),
                "role": role, "access_level": 0}
    if status == 429:
        raise _PermissionProbeError("GitHub permission probe rate limited (429)",
                                reason="rate_limited")
    if status in (401, 403, 404):
        return {"is_maintainer": False, "role": "", "access_level": 0}
    raise RuntimeError(f"github permission probe unavailable (status={status or 'timeout'})")


def _perm_adapter(provider, token, owner, repo, login, owner_type=""):
    roles = maintainer_roles_for(provider, owner_type)
    try:
        from src.domains.mgmt.vcs import create_provider
        res = create_provider(provider).get_collaborator_permission(token, owner, repo, login)
    except _PermissionProbeError:
        raise
    except Exception:
        res = None
    if isinstance(res, dict):
        try:
            lvl = int(res.get("access_level", 0) or 0)
        except (TypeError, ValueError):
            lvl = 0
        role = str(res.get("role") or res.get("role_name") or "").lower()
        perm = str(res.get("permission") or "").lower()
        ok = lvl >= _BOT_MAINTAINER_ACCESS_LEVEL \
            or role in roles or perm in roles
        return {"is_maintainer": ok, "role": role, "access_level": lvl}
    if isinstance(res, str):
        role = res.strip().lower()
        return {"is_maintainer": role in roles,
                "role": role, "access_level": 0}
    return None


def _perm_gitee_v5(provider, token, owner, repo, login, owner_type=""):
    try:
        from src.domains.mgmt.vcs import create_provider
        _ad = create_provider(provider)
    except Exception:
        _ad = None
    if getattr(_ad, "permission_probe_returns_role_dict", False):
        return _perm_adapter(provider, token, owner, repo, login, owner_type=owner_type)
    roles = maintainer_roles_for(provider, owner_type)
    data = get_member_permission(token, owner, repo, login) or {}
    try:
        lvl = int(data.get("access_level", 0) or 0)
    except (TypeError, ValueError):
        lvl = 0
    role = str(data.get("role_name", "") or "").lower()
    ok = lvl >= _BOT_MAINTAINER_ACCESS_LEVEL \
        or str(data.get("permission", "") or "").lower() in roles \
        or role in roles
    return {"is_maintainer": ok, "role": role, "access_level": lvl}


_PERMISSION_NAMES = {
    "github_web": "_perm_github_web",
    "gitee_v5": "_perm_gitee_v5",
    "gitlab_v4": "_perm_adapter",
}


def vcs_user_permission(provider: str, token: str, owner: str, repo: str, login: str,
                        owner_type: str = "") -> dict:
    """归一化某用户在该仓库的权限：{is_maintainer, role, access_level}（方言分派）。"""
    _wd = _dialect_of(provider)
    _name = _PERMISSION_NAMES.get(_wd, "_perm_adapter")
    return globals()[_name](provider, token, owner, repo, login,
                            owner_type=owner_type)


def ensure_bot_maintainer(provider: str, owner: str, repo: str,
                          bot_token: str, bot_username: str, owner_token: str,
                          accept_fn=None, owner_type: str = "") -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    from src.kernel.agent_identity_metrics import observe
    _start = time.monotonic()
    _outcome = "error"
    try:
        with feature_span("repo.agent_identity.ensure_bot_maintainer",
                          {"provider": provider}), \
                feature_profile({"feature": "repo_agent_identity",
                                 "operation": "ensure_bot_maintainer",
                                 "provider": provider}):
            out = _ensure_bot_maintainer_impl(
                provider, owner, repo, bot_token, bot_username, owner_token,
                accept_fn=accept_fn, owner_type=owner_type)
            _outcome = str(out.get("bot_status") or "ok")
            return out
    finally:
        observe("ensure_bot_maintainer", outcome=_outcome, provider=provider,
                elapsed=time.monotonic() - _start)


def _mark_invite_failure(provider: str, invite_status: int, invite_detail: str,
                         invite_exc, out: dict, level: int) -> None:
    reason, retryable = _classify_invite_failure(
        invite_status, invite_detail, invite_exc)
    from src.api.oauth_token import sanitize_upstream_error as _san
    log.warning(f"ensure_bot_maintainer: invite failed ({provider}) "
                f"status={invite_status or 0} reason={reason} "
                f"detail={_san(invite_detail)[:200]}")
    out.update(bot_status="invite_failed", access_level=level,
               reason=reason, retryable=retryable,
               upstream_status=invite_status or 0, detail=invite_detail)


def _owner_type_unavailable_failure(status: int) -> dict:
    return {"bot_status": "error", "reason": "owner_type_unavailable",
            "access_level": 0, "retryable": True,
            "upstream_status": int(status or 0),
            "detail": "仓库归属类型读取失败，无法确定邀请权限，请稍后重试"}


def get_repo_owner_type_status(provider: str, api_token: str,
                               owner: str, repo: str) -> dict:
    """经平台适配器读取仓库所有者类型；未实现该能力的平台返回结构化不可用。"""
    from src.domains.mgmt.vcs import create_provider
    try:
        _adapter = create_provider(provider)
    except Exception as e:
        log.warning(f"owner_type_probe: adapter unavailable provider={provider}: {type(e).__name__}")
        return {"owner_type": "", "ok": False, "status": _invite_http_status(e),
                "error": f"owner_type_probe_unavailable:{type(e).__name__}"}
    _probe = getattr(_adapter, "get_repo_owner_type_status", None)
    if not callable(_probe):
        return {"owner_type": "", "ok": False, "status": 0,
                "error": "owner_type_probe_unavailable"}
    try:
        return _probe(api_token, owner, repo)
    except Exception as e:
        log.warning(f"owner_type_probe: provider={provider} failed: {type(e).__name__}")
        return {"owner_type": "", "ok": False, "status": _invite_http_status(e),
                "error": f"owner_type_probe_failed:{type(e).__name__}"}


def resolve_invite_owner_type(provider: str, owner_token: str,
                              owner: str, repo: str, owner_type: str = "", *,
                              fallback_owner_tokens=(),
                              log_prefix: str = "invite_permission") -> tuple[str, dict | None]:
    """解析平台卡要求的仓库所有者类型；需要类型但探测失败时返回可重试失败。"""
    from src.domains.runtime.public import get_platform_card
    _card = get_platform_card(provider)
    _by_type = {}
    if _card:
        _by_type = dict(getattr(_card, "invite_permission_by_owner_type", {}) or {})
        _by_type = _by_type or dict(
            getattr(_card, "maintainer_roles_by_owner_type", {}) or {})
    _normalized = normalize_owner_type(owner_type)
    if _by_type and not _normalized:
        _status = 0
        for _probe_token in (owner_token, *fallback_owner_tokens):
            if not _probe_token:
                continue
            _info = get_repo_owner_type_status(provider, _probe_token, owner, repo)
            _status = int(_info.get("status") or 0)
            if _info.get("ok") and _info.get("owner_type"):
                _normalized = normalize_owner_type(str(_info.get("owner_type") or ""))
                if _normalized:
                    break
        if not _normalized:
            log.warning(
                f"{log_prefix}: repo owner_type unavailable provider={provider} status={_status}")
            return "", _owner_type_unavailable_failure(_status)
    return _normalized, None


def resolve_invite_permission(provider: str, owner_token: str,
                              owner: str, repo: str, owner_type: str = "", *,
                              fallback_owner_tokens=(),
                              log_prefix: str = "invite_permission") -> tuple[str, dict | None]:
    """按平台卡能力位解析邀请 permission，必要时用候选 owner 令牌探测归属类型。

    需要 owner_type 的平台卡在类型未知且所有候选令牌探测失败时返回可重试失败，
    不做静默默认；调用方无需识别具体平台或 dialect。
    """
    _normalized, _failure = resolve_invite_owner_type(
        provider, owner_token, owner, repo, owner_type,
        fallback_owner_tokens=fallback_owner_tokens, log_prefix=log_prefix)
    if _failure:
        return "", _failure
    return (invite_permission_for(provider, _normalized)
            if _normalized else invite_permission_for(provider)), None


def _probe_bot_maintainer(provider: str, bot_token: str, owner: str,
                          repo: str, bot_username: str,
                          owner_type: str = "") -> dict:
    try:
        perm = vcs_user_permission(provider, bot_token, owner, repo, bot_username,
                                   owner_type=owner_type)
    except Exception as e:
        return {"ok": False, "level": 0,
                "probe_reason": f"permission_probe_failed:{type(e).__name__}",
                "upstream_status": _invite_http_status(e), "detail": str(e)}
    if not isinstance(perm, dict):
        return {"ok": False, "level": 0, "probe_reason": "permission_unverifiable",
                "upstream_status": 0, "detail": ""}
    try:
        level = int(perm.get("access_level") or 0)
    except (TypeError, ValueError):
        level = 0
    role = str(perm.get("role") or "").lower()
    ok = bool(perm.get("is_maintainer")) or level >= _BOT_MAINTAINER_ACCESS_LEVEL \
        or role in maintainer_roles_for(provider, owner_type)
    return {"ok": ok, "level": level, "probe_reason": "",
            "upstream_status": 0, "detail": ""}


def _refresh_bot_maintainer_state(out: dict, provider: str, bot_token: str,
                                  owner: str, repo: str,
                                  bot_username: str,
                                  owner_type: str = "") -> tuple[bool, int, str]:
    _probe = _probe_bot_maintainer(provider, bot_token, owner, repo, bot_username,
                                   owner_type=owner_type)
    _ok = bool(_probe["ok"])
    _level = int(_probe["level"])
    _reason = str(_probe["probe_reason"])
    if _ok:
        out.update(ok=True, bot_status="ok", access_level=_level)
    elif _reason.startswith("permission_probe_failed:"):
        out.update(bot_status="error", reason=_reason, access_level=_level,
                   retryable=True,
                   upstream_status=int(_probe["upstream_status"]),
                   detail=str(_probe["detail"]))
    return _ok, _level, _reason


def _perform_bot_invite(provider: str, owner: str, repo: str,
                        bot_username: str, owner_token: str, permission: str,
                        add_fn) -> dict:
    invite_exc = None
    invite_detail = ""
    invite_detail_obj = ""
    invite_status = 0
    _res = (False, "")
    try:
        if add_fn is not None:
            _res = add_fn(owner_token, owner, repo, bot_username, permission)
        else:
            from src.domains.mgmt.vcs import create_provider
            _res = create_provider(provider).add_collaborator(
                owner_token, owner, repo, bot_username, permission)
    except TypeError:
        try:
            _res = (add_fn(owner_token, owner, repo, bot_username)
                    if add_fn is not None else (False, ""))
        except Exception as e:
            log.warning(f"ensure_bot_maintainer: invite failed ({provider}): {type(e).__name__}")
            invite_exc = e
    except Exception as e:
        log.warning(f"ensure_bot_maintainer: invite failed ({provider}): {type(e).__name__}")
        invite_exc = e
    if isinstance(_res, tuple):
        invite_ok = bool(_res[0]) if _res else False
        if len(_res) > 1 and not invite_ok:
            invite_detail_obj = _res[1]
            invite_detail = str(invite_detail_obj or "")
    else:
        invite_ok = bool(_res)
    if invite_exc is not None:
        invite_status = (_invite_http_status(invite_exc)
                         or _invite_http_status(invite_detail_obj))
        if not invite_detail:
            invite_detail = str(invite_exc)
    elif not invite_ok:
        invite_status = _invite_http_status(invite_detail_obj or invite_detail)
    return {"ok": invite_ok, "detail": invite_detail,
            "status": invite_status, "exc": invite_exc}


def _accept_bot_invitation(provider: str, bot_token: str, owner: str,
                           repo: str, accept_fn) -> bool:
    if callable(accept_fn):
        try:
            return bool(accept_fn(bot_token, owner, repo))
        except Exception as _accept_exc:
            log.warning(f"ensure_bot_maintainer: accept invite failed "
                        f"({provider}): {type(_accept_exc).__name__}")
            return False
    return accept_bot_invite(provider, bot_token, owner, repo)


def _accept_pending_bot_invitation(provider: str, bot_token: str,
                                   owner: str, repo: str) -> bool:
    try:
        return bool(accept_invite_for_repo(bot_token, owner, repo, provider))
    except Exception as _pending_exc:
        log.warning(f"ensure_bot_maintainer: pending invite accept failed "
                    f"({provider}): {type(_pending_exc).__name__}")
        return False


def _resolve_invite_permission(provider: str, owner_type: str,
                               owner_token: str, owner: str,
                               repo: str) -> tuple[str, dict | None]:
    return resolve_invite_permission(
        provider, owner_token, owner, repo, owner_type,
        log_prefix="ensure_bot_maintainer")


def _ensure_bot_maintainer_impl(provider: str, owner: str, repo: str,
                                bot_token: str, bot_username: str,
                                owner_token: str, accept_fn=None,
                                owner_type: str = "") -> dict:
    """owner 令牌邀请 bot → 接受邀请 → 复核维护者门槛。

    门槛由平台卡能力位决定：默认 maintainer_roles（平台卡默认
    admin/maintain/maintainer），非空时按 owner_type 取
    maintainer_roles_by_owner_type（如 GitHub 个人仓 User 认 admin/write/push，
    组织仓 Organization 认 admin/maintain），并保留 access_level >= 40 门槛。
    """
    out = {"ok": False, "bot_status": "not_configured",
           "access_level": 0, "reason": "", "upstream_status": 0,
           "retryable": False, "detail": ""}
    if not bot_token or not bot_username or not owner_token:
        out["reason"] = "missing_credentials"
        return out

    _resolved_owner_type, _ot_failure = resolve_invite_owner_type(
        provider, owner_token, owner, repo, owner_type,
        log_prefix="ensure_bot_maintainer")
    if _ot_failure:
        out.update(_ot_failure)
        return out
    owner_type = _resolved_owner_type

    _ok, _level, _probe_reason = _refresh_bot_maintainer_state(
        out, provider, bot_token, owner, repo, bot_username, owner_type=owner_type)
    if _ok or _probe_reason.startswith("permission_probe_failed:"):
        return out

    _add = None
    try:
        _add, _ = get_collaborator_funcs(provider)
    except Exception:
        _add = None
    _perm, _ot_failure = _resolve_invite_permission(
        provider, owner_type, owner_token, owner, repo)
    if _ot_failure:
        out.update(_ot_failure)
        return out
    _invite = _perform_bot_invite(
        provider, owner, repo, bot_username, owner_token, _perm, _add)
    if not _invite["ok"]:
        if _accept_pending_bot_invitation(provider, bot_token, owner, repo):
            _ok, _level, _probe_reason = _refresh_bot_maintainer_state(
                out, provider, bot_token, owner, repo, bot_username,
                owner_type=owner_type)
            if _ok or _probe_reason.startswith("permission_probe_failed:"):
                return out
        _mark_invite_failure(provider, int(_invite["status"]),
                             str(_invite["detail"]), _invite["exc"], out, _level)
        return out

    if not _accept_bot_invitation(provider, bot_token, owner, repo, accept_fn):
        _ok, _level, _probe_reason = _refresh_bot_maintainer_state(
            out, provider, bot_token, owner, repo, bot_username,
            owner_type=owner_type)
        if _ok or _probe_reason.startswith("permission_probe_failed:"):
            return out
        out.update(bot_status="accept_failed", reason="accept_failed",
                   access_level=_level)
        return out

    _ok, _level, _probe_reason = _refresh_bot_maintainer_state(
        out, provider, bot_token, owner, repo, bot_username,
        owner_type=owner_type)
    if _ok or _probe_reason.startswith("permission_probe_failed:"):
        return out
    out.update(bot_status="insufficient_permission",
               access_level=_level, reason="insufficient_permission")
    return out


def resolve_path_b_host_token(host_user_id, provider: str,
                              host_token_getter=None) -> str:
    if callable(host_token_getter):
        return host_token_getter(host_user_id) or ""
    from src.api.deps import get_user_token_for
    from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
    acc = get_grape_account_by_id(host_user_id)
    if acc and acc.get("username"):
        return get_user_token_for(acc["username"], host_user_id, provider=provider) or ""
    return ""


def repair_path_b_repo_identity(provider: str, repo_row: dict, bot_token: str,
                                bot_username: str, *, host_token_getter=None,
                                persist_cb=None) -> dict:
    host_token = resolve_path_b_host_token(
        repo_row.get("host_user_id"), provider, host_token_getter)
    if not host_token:
        return {"ok": False, "reason": "host_token_missing"}
    owner = str(repo_row.get("repo_owner") or "")
    repo = str(repo_row.get("repo_name") or "")
    owner_type = normalize_owner_type(str(repo_row.get("owner_type") or ""))
    owner_type, _ot_failure = resolve_invite_owner_type(
        provider, host_token, owner, repo, owner_type,
        log_prefix="repair_path_b_repo_identity")
    if _ot_failure:
        return {"ok": False, **_ot_failure}
    out = ensure_bot_maintainer(provider, owner, repo, bot_token,
                                bot_username, host_token, owner_type=owner_type)
    if not out.get("ok"):
        reason = str(out.get("reason") or out.get("bot_status") or "bot_permission_required")
        if reason == "host_token_missing":
            return {"ok": False, "reason": "host_token_missing"}
        return {"ok": False, "reason": reason,
                "bot_status": str(out.get("bot_status") or ""),
                "retryable": bool(out.get("retryable")),
                "upstream_status": int(out.get("upstream_status") or 0),
                "detail": str(out.get("detail") or "")}
    if callable(persist_cb):
        persisted = persist_cb(provider, repo_row, host_token)
        if isinstance(persisted, str) and persisted:
            return {"ok": False, "reason": persisted}
        if persisted is False:
            return {"ok": False, "reason": "persist_failed"}
    return {"ok": True, "reason": "", "host_token": host_token}


def persist_path_b_blocked_reports(provider: str, blocked: list[dict], *,
                                   audit_reason: str = "repair_owner_fallback") -> None:
    try:
        import json as _json
        from src.domains.mgmt.user.db import set_meta_value as _set_meta
        _set_meta(f"path_b_blocked_repos_{provider}",
                  _json.dumps(blocked, ensure_ascii=False))
    except Exception as e:
        log.warning(f"persist path_b blocked meta failed provider={provider}: {e}")
    if not blocked:
        return
    try:
        from src.domains.mgmt.auth.audit import log_audit as _log_audit
        for item in blocked:
            _log_audit("path_b_blocked", detail={
                "repo_key": str(item.get("repo_key") or ""),
                "provider": provider, "reason": str(item.get("reason") or ""),
                "mode": "enforce", "credential_level": "none",
                "agent_identity": "blocked", "source": audit_reason,
            })
    except Exception as e:
        log.warning(f"audit path_b blocked failed provider={provider}: {e}")


def inventory_owner_fallback_repos(provider: str = "gitcode") -> list[dict]:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    from src.kernel.agent_identity_metrics import observe
    _start = time.monotonic()
    _outcome = "error"
    try:
        with feature_span("repo.agent_identity.inventory",
                          {"provider": provider}), \
                feature_profile({"feature": "repo_agent_identity",
                                 "operation": "inventory",
                                 "provider": provider}):
            rows = _inventory_owner_fallback_repos_impl(provider)
            _outcome = "ok"
            return rows
    finally:
        observe("inventory", outcome=_outcome, provider=provider,
                elapsed=time.monotonic() - _start)


def _inventory_owner_fallback_repos_impl(provider: str = "gitcode") -> list[dict]:
    """盘点 host_user_id>0 且无仓库级 bot 凭据的存量托管仓。"""
    from src.domains.mgmt.user.db import _query_path_b_repos, get_path_b_blocked_repos
    rows = _query_path_b_repos(provider)
    blocked = {str(b.get("repo_key") or "")
               for b in get_path_b_blocked_repos(provider) or []}
    out = []
    for row in rows or []:
        _rk = str(row.get("repo_key") or "")
        out.append({
            "repo_key": _rk,
            "provider": provider,
            "repo_owner": str(row.get("repo_owner") or ""),
            "repo_name": str(row.get("repo_name") or ""),
            "host_user_id": row.get("host_user_id"),
            "agent_identity": "blocked" if _rk in blocked else "owner",
        })
    return out


_REPAIR_STATE_LOCK = threading.Lock()
_REPAIR_RUNNING: set[str] = set()
_REPAIR_BATCHES: dict[str, dict] = {}


def start_repair_owner_fallback_repos(provider: str = "gitcode", *,
                                      actor_user_id: str = "") -> dict:
    with _REPAIR_STATE_LOCK:
        if provider in _REPAIR_RUNNING:
            _cur = _REPAIR_BATCHES.get(provider) or {}
            return {"accepted": True, "started": False, "provider": provider,
                    "batch_id": _cur.get("batch_id", "")}
        _batch_id = f"repair-{provider}-{int(time.time() * 1000)}"
        _REPAIR_RUNNING.add(provider)
        _REPAIR_BATCHES[provider] = {
            "batch_id": _batch_id, "provider": provider, "status": "running",
            "result": None, "error": "",
        }

    def _run():
        _result = None
        _error = ""
        _status = "completed"
        try:
            _result = repair_owner_fallback_repos(
                provider, dry_run=False, actor_user_id=actor_user_id)
        except Exception as e:
            _status = "failed"
            _error = f"{type(e).__name__}: {e}"
            log.warning(f"repair_owner_fallback_repos batch failed provider={provider} "
                        f"batch={_batch_id}: {_error}")
        with _REPAIR_STATE_LOCK:
            _REPAIR_BATCHES[provider] = {
                "batch_id": _batch_id, "provider": provider, "status": _status,
                "result": _result, "error": _error,
            }
            _REPAIR_RUNNING.discard(provider)

    threading.Thread(target=_run, daemon=True,
                     name=f"agent-identity-repair-{provider}").start()
    return {"accepted": True, "started": True, "provider": provider,
            "batch_id": _batch_id}


def get_repair_batch_state(provider: str = "gitcode") -> dict:
    with _REPAIR_STATE_LOCK:
        return dict(_REPAIR_BATCHES.get(provider) or {})


def repair_owner_fallback_repos(provider: str = "gitcode", *, dry_run: bool = True,
                                host_token_getter=None,
                                actor_user_id: str = "") -> dict:
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile
    from src.kernel.agent_identity_metrics import observe
    _start = time.monotonic()
    _outcome = "error"
    try:
        with feature_span("repo.agent_identity.repair",
                          {"provider": provider, "dry_run": bool(dry_run)}), \
                feature_profile({"feature": "repo_agent_identity",
                                 "operation": "repair",
                                 "provider": provider}):
            result = _repair_owner_fallback_repos_impl(
                provider, dry_run=dry_run, host_token_getter=host_token_getter,
                actor_user_id=actor_user_id)
            if result.get("repaired"):
                _outcome = "repaired"
            elif result.get("fallback"):
                _outcome = "blocked"
            else:
                _outcome = "ok"
            return result
    finally:
        observe("repair", outcome=_outcome, provider=provider,
                elapsed=time.monotonic() - _start)


def _repair_owner_fallback_repos_impl(provider: str = "gitcode", *, dry_run: bool = True,
                                      host_token_getter=None,
                                      actor_user_id: str = "") -> dict:
    """存量个人托管仓批量补齐 bot 维护者；补不齐的落入 fallback 清单。"""
    rows = inventory_owner_fallback_repos(provider)
    result = {"mode": "dry-run" if dry_run else "execute", "provider": provider,
              "scanned": len(rows), "repaired": [], "fallback": []}
    cfg = {} if dry_run else get_hosting_provider_config(provider)
    import time as _time
    for row in rows:
        rk = row["repo_key"]
        owner = row["repo_owner"]
        repo = row["repo_name"]
        if dry_run:
            result["fallback"].append({"repo_key": rk, "reason": "pending"})
            continue
        _throttle = _repair_throttle_seconds()
        if _throttle > 0:
            _time.sleep(_throttle)
        try:
            bot_token = cfg.get("bot_token") or ""
            bot_username = cfg.get("bot_username") or ""

            def _persist(_provider, _row, _host_token, _rk=rk, _owner=owner,
                         _repo=repo, _bot_token=bot_token,
                         _bot_username=bot_username, _cfg=cfg):
                from src.domains.mgmt.user.db import add_managed_repo
                add_managed_repo(
                    _rk, _owner, _repo,
                    **{_cfg.get("db_bot_token_field") or "bot": _bot_token},
                    bot_username=_bot_username)
                return True

            out = repair_path_b_repo_identity(
                provider, row, bot_token, bot_username,
                host_token_getter=host_token_getter, persist_cb=_persist)
            if out.get("ok"):
                result["repaired"].append({"repo_key": rk, "bot_status": "ok"})
                try:
                    from src.domains.mgmt.auth.audit import log_audit as _audit
                    _audit("repo_agent_identity_resolved",
                           user_id=str(actor_user_id or ""),
                           operator_id=str(actor_user_id or ""),
                           detail={"repo_key": rk, "provider": provider,
                                   "mode": "execute",
                                   "credential_level": "repo_bot",
                                   "agent_identity": "bot",
                                   "source": "repair_batch"})
                except Exception as _ae:
                    log.warning(f"repair audit failed repo={rk}: {_ae}")
            else:
                result["fallback"].append({
                    "repo_key": rk, "reason": str(out.get("reason") or "")})
        except Exception as e:
            result["fallback"].append({"repo_key": rk, "reason": type(e).__name__})
    if not dry_run:
        persist_path_b_blocked_reports(
            provider, result["fallback"], audit_reason="repair_owner_fallback")
    return result

def accept_bot_invite(provider: str, bot_token: str, owner: str, repo: str) -> bool:
    """接受机器人协作邀请（方言分派；未登记方言回退适配器端口）。"""
    try:
        _wd = _dialect_of(provider)
    except Exception:
        _wd = ""
    _accept_name = _ACCEPT_NAMES.get(_collab_family(provider))
    if _accept_name is not None:
        try:
            return bool(globals()[_accept_name](bot_token, owner, repo))
        except Exception as e:
            log.warning(f"accept_bot_invite failed ({provider}): {e}")
            return False
    try:
        from src.domains.mgmt.vcs import create_provider
        return bool(create_provider(provider).accept_collaborator_invite(
            bot_token, owner, repo))
    except Exception as e:
        log.warning(f"accept_bot_invite failed ({provider}): {e}")
        return False


def invite_bot_collaborator(provider: str, api_token: str, bot_token: str,
                            owner: str, repo: str, bot_username: str,
                            owner_type: str = "") -> bool:
    _add, _ = get_collaborator_funcs(provider)
    _perm, _invite_failure = resolve_invite_permission(
        provider, api_token, owner, repo, owner_type,
        log_prefix="invite_bot_collaborator")
    if _invite_failure:
        log.warning(
            "invite_bot_collaborator: repo owner_type unavailable "
            f"provider={provider} status={_invite_failure.get('upstream_status') or 0}")
        return False
    try:
        _res = _add(api_token, owner, repo, bot_username, _perm)
    except TypeError:
        _res = _add(api_token, owner, repo, bot_username)
    ok = _res[0] if isinstance(_res, tuple) else bool(_res)
    if not ok:
        return False
    _accept_name = _ACCEPT_NAMES.get(_collab_family(provider))
    if _accept_name is not None:
        try:
            globals()[_accept_name](bot_token, owner, repo)
        except Exception as _ae:
            log.warning(f"invite_bot_collaborator: accept failed ({provider}): {_ae}")
    return True
