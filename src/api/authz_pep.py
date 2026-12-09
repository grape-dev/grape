"""PEP 侧判定客户端（业务进程 → auth PDP）。

职责边界：
- PEP 只问一次：`POST /v1/check`；拿到 allow / reason 后由业务决定放行或 403；
- 判定不可用 → **AuthzUnavailable**，由业务映射成 503（不是 403，也不能放行）；
- `off / shadow / enforce` 三档：off 不调用；shadow 只记日志（仍放行）；enforce 真拦。

第一批只支持 JWT 主体（human）。API Key / session token 的主体映射在 E4-2 补，
不在本模块里猜——猜错比不判更危险。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

from src.api.contract_versioning import CONTRACT_VERSION
from src.kernel.config import log

MODES = ("off", "shadow", "enforce")


class AuthzUnavailable(RuntimeError):
    """PDP 不可用（网络 / 5xx / 超时）；调用方必须 fail-closed。"""


def mode() -> str:
    value = os.environ.get("GRAPE_AUTHZ_MODE", "off").strip().lower()
    return value if value in MODES else "off"


def base_url() -> str:
    return os.environ.get("GRAPE_AUTHZ_BASE_URL", "http://127.0.0.1:38085").rstrip("/")


def timeout() -> float:
    try:
        return float(os.environ.get("GRAPE_AUTHZ_TIMEOUT", "2"))
    except ValueError:
        return 2.0


def _raise_http(exc) -> None:
    """4xx 是请求/参数问题（由 BFF 映射 400）；其余（401/403/5xx）按不可用处理。"""
    body = exc.read().decode("utf-8", "ignore")[:300]
    if exc.code in (400, 409, 422):
        raise ValueError(body)
    raise AuthzUnavailable(f"HTTP {exc.code}: {body}")


def _send(method: str, path: str, payload: dict) -> dict:
    headers = {"Content-Type": "application/json", "X-Contract-Version": CONTRACT_VERSION}
    token = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()
    if token:
        headers["X-Authz-Token"] = token
    req = urllib.request.Request(
        base_url() + path, data=json.dumps(payload).encode("utf-8"),
        headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        _raise_http(exc)
    except Exception as exc:  # noqa: BLE001 —— 网络/超时/解析，一律不可用
        raise AuthzUnavailable(str(exc)) from exc


def _post(path: str, payload: dict) -> dict:
    return _send("POST", path, payload)


def _put(path: str, payload: dict) -> dict:
    return _send("PUT", path, payload)


def _delete(path: str) -> dict:
    headers = {"X-Contract-Version": CONTRACT_VERSION}
    token = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()
    if token:
        headers["X-Authz-Token"] = token
    req = urllib.request.Request(base_url() + path, headers=headers, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=timeout()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        _raise_http(exc)
    except Exception as exc:  # noqa: BLE001
        raise AuthzUnavailable(str(exc)) from exc


def _get(path: str, params: dict | None = None) -> dict:
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v not in ("", None)})
    url = base_url() + path + (("?" + query) if query else "")
    headers = {"X-Contract-Version": CONTRACT_VERSION}
    token = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()
    if token:
        headers["X-Authz-Token"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        _raise_http(exc)
    except Exception as exc:  # noqa: BLE001
        raise AuthzUnavailable(str(exc)) from exc


def local_mode() -> bool:
    """auth 内嵌 mgmt：判定走进程内函数，不走 HTTP。"""
    return os.environ.get("GRAPE_AUTHZ_LOCAL", "0").strip().lower() in ("1", "true", "yes")


def check(*, subject: str, capability: str, scope: str,
          actor: str | None = None, credential: dict | None = None,
          task_id: str | None = None) -> dict:
    """单次判定；返回 {allow, reason, matched, contract_version}。"""
    payload = {
        "subject": subject, "capability": capability, "scope": scope,
        "actor": actor, "credential": credential or {"kind": "jwt", "tier": "write"},
        "task_id": task_id,
    }
    if local_mode():
        from src.domains.authz import facade

        return facade.check(payload)
    return _post("/v1/check", payload)


def enforce_modules() -> set[str]:
    raw = os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "")
    return {m.strip() for m in raw.split(",") if m.strip()}


def module_of(capability: str) -> str:
    parts = capability.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else capability


def mode_for(capability: str) -> str:
    """全局模式 + 模块级 enforce：off/enforce 直接生效；shadow 下命中模块列表才拦。"""
    base = mode()
    if base in ("off", "enforce"):
        return base
    mod = module_of(capability)
    for m in enforce_modules():
        if mod == m or mod.startswith(m + "."):
            return "enforce"
    return "shadow"


def authorize(*, subject: str, capability: str, scope: str,
              actor: str | None = None, credential: dict | None = None,
              task_id: str | None = None) -> tuple[bool, dict]:
    """按模式执行：off 放行不调用；shadow 记录但放行；enforce 按结论。"""
    m = mode_for(capability)
    if m == "off":
        return True, {"mode": "off", "reason": "AUTHZ_OFF"}

    try:
        res = check(subject=subject, capability=capability, scope=scope,
                    actor=actor, credential=credential, task_id=task_id)
    except AuthzUnavailable as exc:
        if m == "shadow":
            log.warning(f"[AUTHZ] shadow unavailable: {exc}")
            return True, {"mode": "shadow", "reason": "AUTHZ_UNAVAILABLE"}
        raise

    if m == "shadow":
        if not res.get("allow"):
            log.warning(
                f"[AUTHZ] shadow deny subject={subject} cap={capability} "
                f"scope={scope} reason={res.get('reason')}"
            )
        return True, {**res, "mode": "shadow"}

    return bool(res.get("allow")), {**res, "mode": "enforce"}