"""登录渠道账号存在性探测的唯一实现（Issue #5219 / #5297）。

两个 Issue 曾各自在 ``providers.py`` 新增 ``check_login_exists``（#5219 返回 dict、
#5297 返回 str）。同一模块同名异型自动合并不会报错，只会静默顶掉一方，因此这里把
底层实现收口到独立模块，``providers`` 仅保留同名属性的兼容转发。

契约：#5219 的 dict 底座，叠加 #5297 的 ``org_existence_url`` 组织命名空间补探与
「表卡缺键回落文件卡」：

    {status: found|not_found|unknown, verified: bool, http_status: int, reason: str}

调用方（白名单写入闸 / 内测申请闸 / check-account 只读端点）一律消费 dict。
匿名只读、短超时、失败一律 fail-open：判据只认「明确不存在」（404/410 或
200+NOT_EXIST），其余（429/超时/5xx/无端点）都返回 unknown，绝不因第三方抖动阻断
真实用户。
"""

import hashlib
import os
import urllib.parse

from src.kernel.config import log

# ── 结果与超时口径 ──────────────────────────────────────────────────────────
_EXISTENCE_TIMEOUT_DEFAULT_S = 3.0
_EXISTENCE_TIMEOUT_MAX_S = 3.0
_EXISTENCE_STATUS_FOUND = "found"
_EXISTENCE_STATUS_NOT_FOUND = "not_found"
_EXISTENCE_STATUS_UNKNOWN = "unknown"
_EXISTENCE_NOT_FOUND_STATUS = (404, 410)
_OFF_VALUES = ("0", "false", "no", "off")
#: 公开接口「用户不存在」的响应体标记（HTTP 200 包装错误码的渠道用）。
_NOT_FOUND_BODY_MARKERS = (
    "not_exist", "notexist", "not found", "notfound", "no such user", "用户不存在",
)
#: gitcode 实际标记写在 error_code_name / error_message，全字段展开匹配可覆盖。
_EXISTENCE_MARKER_KEYS = (
    "message", "error", "code", "error_code_name", "error_message",
)


def _provider_config(provider: str) -> dict:
    """延迟 import ``providers.get_provider``，避免与 providers 形成模块级循环依赖。"""
    from src.domains.mgmt.auth import providers

    return providers.get_provider(provider) or {}


def _builtin_channel(provider: str) -> dict:
    """延迟 import 文件卡读取，避免模块级循环依赖。"""
    from src.domains.mgmt.auth import providers

    return providers.builtin_channels().get(provider) or {}


def whitelist_verify_enabled() -> bool:
    """存在性探测总开关（环境变量 ``GRAPE_WHITELIST_VERIFY``，默认开启）。

    关闭 = 一律返回 unknown + verified=False，**落库/放行行为不变**（fail-open）。
    用途：离线/无出网部署与测试套件（测试不许真连第三方）关掉出网。
    """
    return str(os.environ.get("GRAPE_WHITELIST_VERIFY", "1")).strip().lower() not in _OFF_VALUES


def whitelist_verify_timeout() -> float:
    """探测超时（秒）：``GRAPE_WHITELIST_VERIFY_TIMEOUT``，缺省 3.0，硬钳 ≤3s。"""
    try:
        val = float(os.environ.get("GRAPE_WHITELIST_VERIFY_TIMEOUT", ""))
    except (TypeError, ValueError):
        return _EXISTENCE_TIMEOUT_DEFAULT_S
    if val <= 0 or val > _EXISTENCE_TIMEOUT_MAX_S:
        return _EXISTENCE_TIMEOUT_DEFAULT_S
    return val


def _existence_url_for(provider: str, cfg: "dict | None", key: str = "existence_url") -> str:
    """存在性探测端点：渠道卡优先，表驱动时回落配置文件的渠道卡。

    D109 后运行时真源可能是 ``grape_t_oauth_channels`` 行（只承载登录三件套），
    ``existence_url`` / ``org_existence_url`` 属登录渠道卡能力位、不在该表列里；
    文件卡是它们的单一真源，因此表卡缺键时显式回落 ``builtin_channels()``，避免
    带外切换真源后能力静默丢失。
    """
    url = str((cfg or {}).get(key) or "").strip()
    if url:
        return url
    try:
        return str(_builtin_channel(provider).get(key) or "").strip()
    except Exception as exc:  # fail-open：拿不到文件卡端点＝该渠道不参与校验
        log.warning(
            "existence_url(file card) 读取失败，按无端点处理: provider=%s key=%s err=%s",
            provider, key, type(exc).__name__,
        )
        return ""


def existence_url(provider: str, login: str) -> str:
    """渠道卡 ``existence_url`` 模板 → 具体探测 URL；无端点/模板非法 → 空串（=不参与校验）。"""
    cfg = _provider_config(provider)
    tpl = _existence_url_for(provider, cfg)
    if "{login}" not in tpl:
        return ""
    return tpl.replace("{login}", urllib.parse.quote(str(login or ""), safe=""))


def mask_login_name(login: str) -> str:
    """登录名脱敏口径（Issue #5219 C）：首 2 位 + 长度 + 哈希后 6 位，不可逆。

    长度 ≤2 的名字全掩码（首 2 位就是全名，等于明文），只保留长度 + 哈希后 6 位。
    """
    s = str(login or "")
    if not s:
        return ""
    digest = hashlib.sha256(s.encode("utf-8")).hexdigest()
    if len(s) <= 2:
        return f"**{len(s)}**{digest[-6:]}"
    return f"{s[:2]}**{len(s)}**{digest[-6:]}"


def _existence_result(status: str, *, http_status: int = 0, reason: str = "") -> dict:
    return {
        "status": status,
        "verified": status == _EXISTENCE_STATUS_FOUND,
        "http_status": int(http_status or 0),
        "reason": reason,
    }


def _probe_existence(provider: str, cfg: "dict", template: str,
                     login: str, timeout: "float | None" = None) -> "tuple[int, dict | None, str]":
    """GET 一个存在性端点；网络/超时异常返回 (0, None, reason)，由调用方 fail-open。"""
    url = template.replace("{login}", urllib.parse.quote(login, safe=""))
    _t = timeout if timeout is not None else whitelist_verify_timeout()
    _proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    _proxies = {"https": _proxy, "http": _proxy} if _proxy else None
    try:
        import requests as _req

        resp = _req.get(
            url,
            headers={
                "Accept": cfg.get("accept_header", "application/json"),
                "User-Agent": "grape-account-existence-check",
            },
            timeout=_t,
            proxies=_proxies,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
    except Exception as e:  # noqa: BLE001 - 超时/断网/DNS 都是「无法确认」，绝不是「不存在」
        reason = "timeout" if "timeout" in type(e).__name__.lower() else "network_error"
        log.warning(f"check_login_exists: provider={provider} login_masked={mask_login_name(login)} "
                    f"probe failed ({type(e).__name__}) -> fail-open")
        return 0, None, reason
    body = None
    if status == 200:
        try:
            body = resp.json()
        except Exception:
            body = None
    return status, body, ""


def check_login_exists(provider: str, login: str, *, timeout: "float | None" = None) -> dict:
    """探测平台账号是否存在（白名单写入闸 / 内测申请闸共用的唯一实现）。

    返回 ``{"status": found|not_found|unknown, "verified": bool, "http_status": int,
    "reason": str}``。调用方语义：not_found → 拒绝落库/提交；其余 → fail-open 放行。

    - 只认渠道卡声明的 ``existence_url``（无需鉴权的 GET）；缺键时回落文件卡。
    - ``not_found`` 仅认 HTTP 404/410 或 200 响应体含 ``NOT_EXIST`` 标记；
    - 用户端点 404/410 且渠道声明 ``org_existence_url``（如 gitee 组织命名空间）时
      补探一次组织端点：200 → ``found``，404/410 → ``not_found``，其余 → ``unknown``；
    - 429/403/5xx/超时/无 ``existence_url``（如华为）→ ``unknown``（fail-open）。
    """
    provider = str(provider or "").strip().lower()
    name = str(login or "").strip()
    if not name:
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="login_empty")
    if not whitelist_verify_enabled():
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="verify_disabled")
    try:
        cfg = _provider_config(provider)
    except Exception as e:
        log.warning(f"check_login_exists: provider {provider} config read failed: {e}")
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="config_error")
    template = _existence_url_for(provider, cfg)
    if not template or "{login}" not in template:
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN, reason="no_anonymous_lookup")

    status, body, probe_reason = _probe_existence(provider, cfg, template, name, timeout)
    if status in _EXISTENCE_NOT_FOUND_STATUS:
        org_template = _existence_url_for(provider, cfg, "org_existence_url")
        if not org_template:
            return _existence_result(_EXISTENCE_STATUS_NOT_FOUND,
                                     http_status=status, reason=f"http_{status}")
        # 组织命名空间（如 gitee `oschina`/`mindspore`）在 /users 下是 404，
        # 但确实是合法账号；补探组织端点，仍失败才判不存在。
        org_status, _, org_reason = _probe_existence(provider, cfg, org_template, name, timeout)
        if org_status == 200:
            return _existence_result(_EXISTENCE_STATUS_FOUND,
                                     http_status=status, reason="org_namespace")
        if org_status in _EXISTENCE_NOT_FOUND_STATUS:
            return _existence_result(_EXISTENCE_STATUS_NOT_FOUND,
                                     http_status=status, reason=f"http_{status}+org_{org_status}")
        log.info(f"check_login_exists: provider={provider} login_masked={mask_login_name(name)} "
                 f"org probe status={org_status}, fail-open")
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN,
                                 http_status=org_status, reason=org_reason or "org_probe_unknown")
    if status == 200:
        if isinstance(body, dict):
            # 先判身份字段 = found：真实用户对象的 bio/company/description/location 等
            # 自由文本可能含「404 not found」「NotFound Inc.」，全字段扫描会误伤真实用户。
            if body.get("id") or body.get("login") or body.get("user_name"):
                return _existence_result(_EXISTENCE_STATUS_FOUND,
                                         http_status=status, reason="ok")
            # 无身份字段才做「不存在」标记扫描，且只扫错误类字段（不扫资料自由文本）；
            # gitcode 200+NOT_EXIST 包装体无 id/login，标记在 error_code_name，仍落 not_found。
            markers = " ".join(str(body.get(k) or "") for k in _EXISTENCE_MARKER_KEYS).lower()
            if "not_exist" in markers or any(m in markers for m in _NOT_FOUND_BODY_MARKERS):
                return _existence_result(_EXISTENCE_STATUS_NOT_FOUND,
                                         http_status=status, reason="not_exist_body")
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN,
                                 http_status=status, reason="unrecognized_body")
    if status == 429:
        return _existence_result(_EXISTENCE_STATUS_UNKNOWN,
                                 http_status=status, reason="rate_limited")
    # 403 / 5xx / 超时 / 其它非 200：无法判定，不得阻断用户。
    reason = probe_reason or (f"http_{status}" if status else "network_error")
    log.info(f"check_login_exists: provider={provider} login_masked={mask_login_name(name)} "
             f"probe status={status}, fail-open")
    return _existence_result(_EXISTENCE_STATUS_UNKNOWN, http_status=status, reason=reason)
