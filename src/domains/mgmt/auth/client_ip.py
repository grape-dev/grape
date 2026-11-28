"""客户端 IP 解析（``TRUSTED_PROXY_IPS`` 口径的唯一实现）。

Issue #4481 复审（PR #2378 Required）：内测申请入口把 ``grape_auth._get_client_ip``
逐行复制了一份，信任策略调整要改两处，且两份必然会漂移——一处收紧、另一处仍放行
就等于没收紧。这里收敛为唯一实现，两个入口都委托进来：

- ``X-Forwarded-For`` **只在**对端落在 ``TRUSTED_PROXY_IPS`` 里时才被采信（取首段）；
- 其余一律用 socket 对端地址（``request.client.host``），客户端无法伪造。

``TRUSTED_PROXY_IPS`` 语义与 D46 P2-1 完全一致（逗号分隔，空白忽略）。
"""
from __future__ import annotations

import os

#: 环境变量名（与 runtime 侧 IP 封禁口径同名，便于运维只配一处）。
TRUSTED_PROXY_ENV = "TRUSTED_PROXY_IPS"


def trusted_proxies() -> list[str]:
    """可信代理地址清单（空 env → 空列表，即完全不信任 XFF）。"""
    raw = (os.environ.get(TRUSTED_PROXY_ENV, "") or "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def get_client_ip(request) -> str:
    """取请求的客户端 IP；``request`` 为空/无 client 时返回空串。

    匿名入口（内测申请）与账号体系（登录/验证码/审计）共用本函数，保证「同一个人
    在两处看到同一个 IP」，限流归属不会因入口不同而分裂。
    """
    if request is None:
        return ""
    xff = (request.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    proxies = trusted_proxies()
    client = getattr(request, "client", None)
    peer = getattr(client, "host", "") or ""
    if xff and proxies and peer in proxies:
        return xff
    return peer