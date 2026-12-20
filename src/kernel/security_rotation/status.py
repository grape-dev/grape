"""security_rotation.status — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import os
from datetime import datetime, timedelta

from .contract import DOMAINS, ENV_SECRET_NAMES, RotationError, _coerce_now, _iso, log
from .policy import _auto_mode_error, _is_shared, _parse_rotation_policy, _pending_since_iso, _read_domain_state, _resolve_config_path, _rotation_armed, _shared_backend_warning
from .shared import _leader_lock_key, _leader_lock_ttl
from . import hooks as _hooks


def _domain_status(cfg: dict, domain: str, now: datetime, policy: dict,
                   global_enabled: bool) -> dict:
    dp = policy["domains"][domain]
    effective = bool(global_enabled and dp["enabled"])
    env_name = ENV_SECRET_NAMES[domain]
    env_fallback = bool((os.environ.get(env_name, "") or "").strip())
    base = {
        "domain": domain,
        "mode": policy.get("mode"),
        "propagation_seconds": policy.get("propagation_seconds"),
        "armed": bool(_rotation_armed(policy) and dp["enabled"]),
        "global_enabled": bool(global_enabled),
        "domain_enabled": bool(dp["enabled"]),
        "enabled": effective,
        "configured": False,
        "pool_configured": False,
        "env_fallback": env_fallback,
        "pool_kids": [],
        "kids": [],
        "kid_current": "",
        "current_kid": "",
        "last_rotated_at": None,
        "next_rotation_at": None,
        "due": False,
        "retirable": [],
        "retire_after": {},
        "pending": False,
        "pending_kid": None,
        "pending_since": None,
        "pending_old_kid": None,
        "pending_error": None,
        "interval_days": dp["interval_days"],
        "grace_seconds": dp["grace_seconds"],
        "grace_days": dp["grace_days"],
        "grace_minutes": dp["grace_minutes"],
        "grace_ttl_error": dp.get("grace_ttl_error", ""),
        "state": "unconfigured" if effective else "disabled",
        "error": None,
    }
    block = cfg.get(domain)
    if block is None:
        return base
    if not isinstance(block, dict):
        base["state"] = "invalid" if effective else "disabled"
        base["error"] = f"{domain} 配置块必须是对象"
        return base
    raw = block.get("secret_keys")
    if raw is not None and not isinstance(raw, str):
        base["state"] = "invalid" if effective else "disabled"
        base["error"] = f"{domain}.secret_keys 必须是字符串"
        return base
    configured = isinstance(raw, str) and bool(raw.strip())
    base["configured"] = configured
    base["pool_configured"] = configured
    if configured:
        base["env_fallback"] = False
    if not configured:
        return base
    try:
        state = _read_domain_state(block, domain)
    except RotationError as e:
        base["state"] = "invalid" if effective else "disabled"
        base["error"] = str(e)
        return base
    if state is None:
        return base
    pool, current, retire, last = (
        state["pool"], state["current"], state["retire"], state["last"])
    kids = list(pool.keys())
    interval_seconds = dp["interval_seconds"]
    due = bool(effective and last is not None
               and now >= last + timedelta(seconds=interval_seconds))
    retirable = sorted(
        kid for kid in pool
        if kid != current and kid in retire and retire[kid] <= now)
    pending = state["pending"]
    base.update({
        "pool_kids": kids,
        "kids": kids,
        "kid_current": current,
        "current_kid": current,
        "last_rotated_at": _iso(last) if last is not None else None,
        "next_rotation_at": (_iso(last + timedelta(seconds=interval_seconds))
                             if last is not None else None),
        "due": due,
        "retirable": retirable,
        "retire_after": {kid: _iso(dt) for kid, dt in retire.items()},
        "pending": bool(pending["kid"] is not None or pending["invalid"]),
        "pending_kid": pending["kid"],
        "pending_since": _pending_since_iso(pending),
        "pending_old_kid": pending["old_kid"],
        "pending_error": pending["error"],
    })
    if not effective:
        base["state"] = "disabled"
    elif last is None:
        base["state"] = "baseline"
        base["due"] = False
    elif due:
        base["state"] = "due"
    else:
        base["state"] = "not_due"
    return base


def rotation_status(now=None, config_path=None) -> dict:
    """只读状态快照（绝不返回 secret 值）；config 缺失时返回全局关闭的空状态。"""
    path = _resolve_config_path(config_path)
    now_dt = _coerce_now(now)
    cfg, exists = _hooks.read_config(path)
    policy = _parse_rotation_policy(cfg)
    warnings = list(policy.get("warnings") or [])
    for warning in warnings:
        log.warning(f"security rotation status warning: {warning}")
    domains = {
        domain: _domain_status(cfg, domain, now_dt, policy, policy["enabled"])
        for domain in DOMAINS
    }
    mode_error = policy.get("mode_error") if not policy.get("mode_valid") else _auto_mode_error(policy)
    pending_domains = [d for d in DOMAINS if domains[d].get("pending")]
    top_pending_kid = None
    top_pending_since = None
    if len(pending_domains) == 1:
        top_pending_kid = domains[pending_domains[0]].get("pending_kid")
        top_pending_since = domains[pending_domains[0]].get("pending_since")
    leader_lock = None
    if _is_shared(policy) or _hooks.storage_is_db():
        leader_lock = {
            "required": True,
            "key": _leader_lock_key(path),
            "ttl": _leader_lock_ttl(policy),
        }
    result = {
        "ok": True,
        "config_path": path,
        "config_exists": exists,
        "storage": "db" if _hooks.storage_is_db() else "file",
        "now": _iso(now_dt),
        "enabled": policy["enabled"],
        "mode": policy.get("mode"),
        "mode_valid": bool(policy.get("mode_valid")),
        "mode_error": mode_error,
        "shared_backend_warning": _shared_backend_warning(policy),
        "propagation_seconds": policy.get("propagation_seconds"),
        "armed": _rotation_armed(policy),
        "warnings": warnings,
        "pending_kid": top_pending_kid,
        "pending_since": top_pending_since,
        "pending": {
            d: {"kid": domains[d]["pending_kid"],
                "since": domains[d]["pending_since"]}
            for d in pending_domains
        },
        "leader_lock": leader_lock,
        "check_interval_minutes": policy["check_interval_minutes"],
        "domains": domains,
    }
    return result
