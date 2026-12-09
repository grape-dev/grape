"""域间服务令牌——用于 /internal/* 端点互信认证（Issue #699 Phase 5）.

设计依据：docs/weekly-09/grape-unified-implementation-design.md §7.8.7.

HMAC-SHA256 签名 + TTL 60s + 常量时间比较，防重放和时序攻击。
单机模式（GRAPE_SERVICE_SECRET 未设置）自动跳过认证。

令牌格式：
    - 无 scope（兼容旧格式）：{source}.{target}.{timestamp}.{hmac_sha256}
    - 带 scope（Issue #6219 受限鉴权）：{source}.{target}.{scope}.{timestamp}.{hmac_sha256}

Issue #6219：无人值守 sre 需要调用 persist 入口，但不能全局放开 requireAdmin。
这里提供「仅在 persist scope 下有效」的受限 service token——普通令牌（无 scope）
无法通过 ``expected_scope="persist"`` 校验，实现最小权限，不扩大既有鉴权面。

使用方式：
    # 生成（客户端）
    from src.kernel.auth_sdk.service_token import generate_service_token
    token = generate_service_token("runtime", target_service="mgmt")

    # 验证（服务端中间件）
    from src.kernel.auth_sdk.service_token import verify_service_token
    ok = verify_service_token(token, expected_target="mgmt")

    # 受限 persist 入口（Issue #6219）
    from src.kernel.auth_sdk.service_token import (
        generate_persist_service_token, verify_persist_service_token,
    )
    token = generate_persist_service_token("sre")
    ok = verify_persist_service_token(token)
"""
from __future__ import annotations

import hmac
import hashlib
import os
import time

# 服务密钥（集群模式必须设置；单机模式为空→跳过认证）
SERVICE_SECRET = os.environ.get("GRAPE_SERVICE_SECRET", "")

# 令牌 TTL（秒）
TOKEN_TTL = 60

# 时钟漂移容忍（秒）
CLOCK_SKEW = 5

# Issue #6219：persist 入口专属 scope——只授权 persistRun 入口，不全局放开鉴权。
PERSIST_SCOPE = "persist"


def _parse_scope(scope) -> tuple[str, bool]:
    """scope 归一化：返回 ``(归一化值, 是否合法)``。

    - 空 scope 合法（无 scope 通用令牌），归一为空串；
    - 含 ``.`` 会破坏令牌分段，判为非法——调用方必须显式失败，禁止降级为通用令牌。
    """
    value = str(scope or "").strip().lower()
    if not value:
        return "", True
    if "." in value:
        return "", False
    return value, True


def generate_service_token(
    service_name: str,
    target_service: str = "",
    scope: str = "",
) -> str:
    """生成短期服务令牌（TTL 60s）。

    Args:
        service_name: 调用方服务名（如 "runtime"）
        target_service: 目标服务名（如 "mgmt"），可选
        scope: 受限作用域（如 ``persist``），可选；非空时令牌只在该 scope 下有效

    Returns:
        令牌字符串 "{source}.{target}.{timestamp}.{hmac_sha256}"（无 scope）或
        "{source}.{target}.{scope}.{timestamp}.{hmac_sha256}"（带 scope）；
        单机模式（SERVICE_SECRET 为空）返回空串。
    """
    if not SERVICE_SECRET:
        # 集群模式下密钥未设置——告警（middleware 会 fail-closed 拒绝请求）
        if os.environ.get("GRAPE_MODE", "").strip().lower() == "cluster":
            from src.kernel.config import log
            log.warning(
                "generate_service_token called in cluster mode but "
                "GRAPE_SERVICE_SECRET not set; returning empty token "
                "(requests will be rejected by InternalAuthMiddleware)"
            )
        return ""
    ts = str(int(time.time()))
    sc, valid = _parse_scope(scope)
    if not valid:
        # 非法 scope（如 persist.admin）显式失败，绝不降级为无 scope 通用令牌。
        return ""
    if sc:
        payload = f"{service_name}.{target_service}.{sc}.{ts}"
    else:
        payload = f"{service_name}.{target_service}.{ts}"
    sig = hmac.new(
        SERVICE_SECRET.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


def verify_service_token(
    token: str,
    expected_target: str = "",
    expected_scope: str = "",
) -> bool:
    """验证服务令牌（TTL + HMAC + 常量时间比较）。

    Args:
        token: 令牌字符串（4 段旧格式或 5 段带 scope 格式）
        expected_target: 期望的目标服务名（空则不校验）
        expected_scope: 期望的受限作用域；非空时只接受带匹配 scope 的令牌——旧的无
            scope 令牌一律拒绝；空时只接受无 scope 令牌——带 scope 的（如 persist）
            令牌一律拒绝（最小权限，persist 令牌仅 persist 入口通过）。非法值 fail-closed。

    Returns:
        True 表示验证通过；单机模式（SERVICE_SECRET 为空）始终返回 True。
    """
    if not SERVICE_SECRET:
        # 单机模式跳过验证；集群模式下 middleware 已 fail-closed 拦截
        return True  # single-mode skip
    if not token:
        return False
    parts = token.split(".")
    if len(parts) == 4:
        source, target, ts_str, sig = parts
        scope = ""
    elif len(parts) == 5:
        source, target, scope, ts_str, sig = parts
    else:
        return False
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    age = time.time() - ts
    if age > TOKEN_TTL or age < -CLOCK_SKEW:
        return False
    if expected_target and target != expected_target:
        return False
    want_scope, valid_scope = _parse_scope(expected_scope)
    if not valid_scope:
        # 期望 scope 非法：fail-closed，不做「非法即不校验」的降级。
        return False
    if want_scope and scope != want_scope:
        return False
    if scope and not want_scope:
        # 带 scope 的令牌只在其 scope 被显式要求时通过（persist 令牌不得作通用内部凭据）。
        return False
    if scope:
        payload = f"{source}.{target}.{scope}.{ts_str}"
    else:
        payload = f"{source}.{target}.{ts_str}"
    expected_sig = hmac.new(
        SERVICE_SECRET.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def generate_persist_service_token(service_name: str = "sre") -> str:
    """生成仅授权 persist 入口的受限服务令牌（Issue #6219）。"""
    return generate_service_token(service_name, scope=PERSIST_SCOPE)


def verify_persist_service_token(token: str) -> bool:
    """校验 persist 入口受限服务令牌；普通（无 scope）令牌不通过。"""
    return verify_service_token(token, expected_scope=PERSIST_SCOPE)
