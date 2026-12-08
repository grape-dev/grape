"""上游 HTTP 唯一入口：平台卡私有 CA + 带 token 请求不跟随重定向。

Issue #3580 复审（对齐 PR #1854 的两个实现点）：

1. **私有 CA**：自建 GitLab 常用企业自签 CA，平台卡上已声明 `ca_bundle`（PEM 绝对路径），
   但此前只注入到 git 传输层（`repogit` 的 `GIT_CONFIG http.sslCAInfo`）；API 侧
   （列仓/托管/建钩/Issue/MR）仍用默认 SSL 上下文 → 自建实例全链路 TLS 失败。
   本模块按 `api_base` 前缀匹配平台卡，把 `ca_bundle` 用于 urllib 的 SSL 上下文。
2. **不跟随重定向**：GitLab 方言族的上游请求带 `PRIVATE-TOKEN`，urllib 在 3xx 时会
   把同一份 header 带到重定向目标（可能异域）；故该方言族一律不跟随，3xx 以
   `HTTPError` 上抛由调用方按上游错误处理（PR 的 `allow_redirects=False` 同口径）。
   其它平台保持存量语义（跟随），零回归。

Issue #5407（仓库改名 307/308）：

3. **跟随一次 + 重放同一请求**：urllib 默认语义对 307/308 的 POST 直接抛 `HTTPError`，
   301/302 的 POST 又会降级成 GET（丢 body）——仓库改名后写操作（评论/建单/推送）因此
   全链路断流。允许跟随的方言族改由 `_FollowOnceRedirect` 处理：301/302/307/308
   按**原 method + 原 body + 原请求头**重放（有意偏离 RFC 的 GET 降级：改名重定向
   只表达「资源换了地址」，不代表方法可以改变）。
   **303 例外**：RFC 7231 §6.4.4 的 303 表示「原请求已被上游受理并处理」，写请求
   （POST/PUT/PATCH/DELETE）再重放等于二次提交，故一律不跟随（`HTTPError` 上抛，
   调用方出可操作错误）；只有 GET/HEAD 的 303 才按原方法跟随一次。
   备注：308 依赖解释器 `HTTPRedirectHandler.http_error_308`（Python ≥3.11 提供；
   3.10 无此方法，308 仍以 `HTTPError` 上抛）——部署镜像 3.12 可用。
4. **仅跟随一次、仅同源**：请求带 `_grape_redirect_hops` 标记，已跟过一次再遇 3xx 即不
   跟随（防循环，交调用方出可操作提示）；跨域落点一律不跟随（Out of Scope），
   `strip_credentials` 作为二道防线保证即便跟随也不外带 `Authorization`/`PRIVATE-TOKEN`/`Cookie`。

用法（调用点保持自己的错误包装与 span）：

    from src.kernel.upstream_http import open_with_policy
    with open_with_policy(req, timeout=30) as resp:
        ...
"""
from __future__ import annotations

import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

from src.kernel.config import log

# 平台卡策略缓存：api_base → (解析时刻, ca_bundle, allow_redirects)。
# 必须有 TTL：管理面改卡（ca_bundle / 方言）后若靠进程重启才生效，等于运维
# 无法在线修 TLS/重定向策略（架构复审 P2-4）。60s 与卡本身的读取节奏同量级。
_POLICY_TTL_SECONDS = int(os.environ.get("UPSTREAM_POLICY_TTL_SECONDS", "60"))
# 默认 timeout 30s 的来源与 mgmt/vcs/base.py 同口径（2026-11-23 实测：上游
# /user p50≈0.97s、上界 1.74s；30s ≈ 17 倍余量）。
_POLICY_CACHE: "dict[str, tuple[float, str, bool]]" = {}

# 需要处理的 3xx（其余 3xx 交给 urllib 默认语义/调用方）
_REDIRECT_CODES = (301, 302, 303, 307, 308)
# 凭据类请求头：跨域落点必须剥离（防 token 泄漏到异域）
_CREDENTIAL_HEADERS = ("authorization", "private-token", "cookie")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """3xx 直接抛 HTTPError（redirect_request 返回 None 即不跟随）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _origin(url: str) -> str:
    """url → scheme://host[:port]（默认端口归一：http 80 / https 443）。"""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except Exception:  # noqa: BLE001 - 畸形 URL 按「异域」处理
        return ""
    if not parts.scheme or not parts.hostname:
        return ""
    scheme = parts.scheme.lower()
    port = parts.port
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{parts.hostname.lower()}"
    return f"{scheme}://{parts.hostname.lower()}:{port}"


def same_origin(left: str, right: str) -> bool:
    """两个 URL 是否同源（scheme + host + port 全等才算）。"""
    o = _origin(left)
    return bool(o) and o == _origin(right)


def strip_credentials(headers: dict, *, cross_origin: bool) -> dict:
    """重定向重放用的请求头副本：跨域落点剥离凭据头，同源原样返回。

    Out of Scope 已明确「跨域不跟随」，本函数是二道防线——任何调用方即便对异域
    发请求也不会带上平台 token（安全硬约束）。当前唯一调用点在 `same_origin` 判定
    之后，故实参恒为 False；保留该参数是为将来解禁跨域跟随时不改调用面。
    """
    if not cross_origin:
        return dict(headers or {})
    return {k: v for k, v in (headers or {}).items()
            if str(k).strip().lower() not in _CREDENTIAL_HEADERS}


def is_redirect_code(code) -> bool:
    """上游状态码是否属于本模块处理的 3xx 家族（供调用方出可操作错误）。"""
    try:
        return int(code) in _REDIRECT_CODES
    except (TypeError, ValueError):
        return False


def location_of(headers) -> str:
    """响应头 → Location 落点（大小写不敏感；缺失返空串）。"""
    for key, value in (headers or {}).items() if hasattr(headers or {}, "items") else []:
        if str(key).strip().lower() == "location":
            return str(value or "").strip()
    try:
        return str((headers or {}).get("Location") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


class _FollowOnceRedirect(urllib.request.HTTPRedirectHandler):
    """301/302/307/308 原样重放一次，仅同源（Issue #5407）。

    - method / body / 请求头全部保留（含同源 `Authorization`）；
    - **303 不重放写请求**（RFC 7231 §6.4.4：原请求已处理，重放 POST = 二次提交）；
      只有 GET/HEAD 的 303 按原方法跟随；
    - 每条链只跟一次（`_grape_redirect_hops` 标记），第二次 3xx 返回 None →
      urllib 抛 `HTTPError`，由调用方按「仓库可能已改名」给出可操作提示；
    - 跨域落点不跟随（Out of Scope）：同样返回 None 上抛，绝不把 token 带去异域。
    """

    max_repeats = 1
    max_redirections = 1

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        if not is_redirect_code(code):
            return None
        if int(code) == 303:
            _method = str(req.get_method() or "GET").upper()
            if _method not in ("GET", "HEAD"):
                # 303 = 「原请求已处理、结果在 Location」：写请求重放会重复提交
                log.warning("upstream_http: 303 on %s not replayed "
                            "(request already processed upstream)", _method)
                return None
        if int(getattr(req, "_grape_redirect_hops", 0) or 0) >= 1:
            # 已跟过一次：不再跟随（防循环 / 防多跳链）
            return None
        old_url = str(getattr(req, "full_url", "") or "")
        if not same_origin(old_url, newurl):
            # 跨域不跟随（Out of Scope）；即便跟随也会经 strip_credentials 剥凭据
            log.warning("upstream_http: cross-origin redirect refused "
                        f"({_origin(old_url)} -> {_origin(newurl)})")
            return None
        new_headers = strip_credentials(dict(getattr(req, "headers", None) or {}),
                                        cross_origin=False)
        new_req = urllib.request.Request(
            newurl, data=getattr(req, "data", None), headers=new_headers,
            method=req.get_method())
        # 标记已跟随一次：后续 3xx 直接被拒绝
        new_req._grape_redirect_hops = int(getattr(req, "_grape_redirect_hops", 0) or 0) + 1
        new_req._grape_redirect_from = old_url
        return new_req


def _api_base_key(url: str) -> str:
    """url → 候选 api_base 前缀键（按卡 api_base 匹配时的比对用：scheme://host[:port]）。"""
    import urllib.parse as _up
    try:
        parts = _up.urlsplit(url)
    except Exception:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def policy_for(url: str) -> "tuple[str, bool]":
    """url → (ca_bundle, allow_redirects)。

    匹配序：平台卡 `api_base` 前缀命中 → 该卡策略；无命中（未登记平台/裸下载地址）→
    ("", True) = 存量语义。
    """
    key = _api_base_key(url)
    if not key:
        return "", True
    import time as _time

    cached = _POLICY_CACHE.get(key)
    if cached is not None and (_time.time() - cached[0]) < _POLICY_TTL_SECONDS:
        return cached[1], cached[2]
    ca_bundle, allow_redirects = "", True
    try:
        # 分层约束（check-arch R1 HARD）：kernel 只能经能力端口取平台卡——
        # 装配层把 vcs_cards 端口绑定到 domains 实现，kernel 侧不出现 domains import。
        from src.kernel.ports import vcs_cards as _vcs_cards

        for provider in _vcs_cards.list_vcs_platforms():
            card = _vcs_cards.get_platform_card(provider)
            api_base = str(getattr(card, "api_base", "") or "").rstrip("/")
            if not api_base or not (url == api_base or url.startswith(api_base + "/")):
                continue
            ca_bundle = str(getattr(card, "ca_bundle", "") or "")
            # GitLab 方言族：带 token 的上游请求不跟随重定向（见模块 docstring）
            allow_redirects = str(getattr(card, "dialect", "") or "") != "gitlab"
            break
    except Exception as e:  # noqa: BLE001
        log.debug(f"upstream_http: card policy lookup skipped: {e}")
        return "", True
    _POLICY_CACHE[key] = (_time.time(), ca_bundle, allow_redirects)
    return ca_bundle, allow_redirects


def reset_cache() -> None:
    """测试用：改卡后强制下次重新解析（卡本身也有 TTL，这里只是避免跨用例串味）。"""
    _POLICY_CACHE.clear()


def ssl_context(ca_bundle: str) -> "ssl.SSLContext | None":
    """ca_bundle（PEM 绝对路径）→ SSL 上下文；空/不可读 → None（系统 CA，存量语义）。"""
    if not ca_bundle:
        return None
    try:
        return ssl.create_default_context(cafile=ca_bundle)
    except Exception as e:  # noqa: BLE001
        log.warning(f"upstream_http: ca_bundle 加载失败，回落系统 CA: {ca_bundle}: {e}")
        return None


def open_with_policy(req, *, timeout: float = 30.0, ca_bundle: str = "",
                     allow_redirects: "bool | None" = None):
    """按策略执行请求（返回 urllib 响应；非 2xx 抛 HTTPError，调用方自行包装）。

    - `ca_bundle` 显式给定（调用方已拿到卡）优先；空则按 url 查卡策略；
    - `allow_redirects` 显式给定优先；None 则按 url 查卡策略。
    - 允许跟随时走 `_FollowOnceRedirect`（跟随一次 + 原样重放，Issue #5407）；
      跟随后的落点地址可由 `resp.geturl()` 取到，供调用方解析规范 owner/repo。
    """
    # 假请求替身（测试里常见的 `_Req` monkeypatch）没有 full_url：退回直接 urlopen，
    # 保住"打桩 urllib.request.urlopen"这条既有通道；真实 urllib Request 不会被走到。
    _url = getattr(req, "full_url", None)
    if _url is None:
        return urllib.request.urlopen(req, timeout=timeout)
    ca, policy_redirects = policy_for(_url)
    ca = ca_bundle or ca
    follow = policy_redirects if allow_redirects is None else allow_redirects
    handlers: list = []
    ctx = ssl_context(ca)
    if ctx is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    handlers.append(_FollowOnceRedirect() if follow else _NoRedirect())
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)