"""PEP 侧判定客户端。

authz 数据只归 mgmt 进程：mgmt 本地调用 facade.check；event/worker/insight
通过 GSB 调 mgmt `/internal/authz/check`，不得直接初始化 authz DB。
判定不可用 → AuthzUnavailable → 503，不降级放行。
"""

from __future__ import annotations

import os

from src.kernel.config import log

MODES = ("off", "shadow", "enforce")
_GSB_CLIENT = None


class AuthzUnavailable(RuntimeError):
    """PDP 不可用（DB/内部异常）；调用方必须 fail-closed。"""


def mode() -> str:
    value = os.environ.get("GRAPE_AUTHZ_MODE", "off").strip().lower()
    return value if value in MODES else "off"


def check(*, subject: str, capability: str, scope: str,
          actor: str | None = None, credential: dict | None = None,
          task_id: str | None = None) -> dict:
    """单次判定；返回 {allow, reason, matched}。"""
    payload = {
        "subject": subject, "capability": capability, "scope": scope,
        "actor": actor, "credential": credential or {"kind": "jwt", "tier": "write"},
        "task_id": task_id,
    }
    try:
        from src.kernel.gsb.provider import caller_domain
        domain = caller_domain()
    except Exception:
        domain = None
    try:
        if domain == "mgmt":
            from src.domains.authz import facade
            return facade.check(payload)
        if domain not in ("runtime", "insight"):
            raise AuthzUnavailable(f"AUTHZ_PROCESS_DOMAIN_UNKNOWN: {domain!r}")
        # 2.2 / A11：runtime/insight 只能走 GSB，不在本进程访问 authz DB。
        global _GSB_CLIENT
        if _GSB_CLIENT is None:
            from src.kernel.gsb.client import GsbClient
            _GSB_CLIENT = GsbClient("mgmt", caller_name=os.environ.get("GRAPE_SERVICE_NAME", "authz-pep"))
        return _GSB_CLIENT.post("/internal/authz/check", json_data=payload, idempotent=True)
    except AuthzUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 —— 判定链路异常一律按不可用处理
        raise AuthzUnavailable(str(exc)) from exc


def enforce_modules() -> set[str]:
    raw = os.environ.get("GRAPE_AUTHZ_ENFORCE_MODULES", "")
    return {m.strip() for m in raw.split(",") if m.strip()}


def module_of(capability: str) -> str:
    parts = capability.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else capability


def module_enforced(capability: str) -> bool:
    """模块是否在 `GRAPE_AUTHZ_ENFORCE_MODULES` 里（含子模块前缀匹配）。"""
    mod = module_of(capability)
    return any(mod == m or mod.startswith(m + ".") for m in enforce_modules())


def mode_for(capability: str) -> str:
    """全局模式 + 模块级 enforce：off/enforce 直接生效；shadow 下命中模块列表才拦。"""
    base = mode()
    if base in ("off", "enforce"):
        return base
    return "enforce" if module_enforced(capability) else "shadow"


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