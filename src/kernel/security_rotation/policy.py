"""security_rotation.policy — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime

from src.kernel import security_config as _sc
from src.kernel.llm_ticket_ttl import (
    llm_ticket_grace_default_minutes,
    llm_ticket_grace_min_minutes,
    llm_ticket_ttl_seconds,
)
from .contract import DOMAINS, ENV_SECRET_NAMES, RotationError, _DEFAULT_CHECK_MINUTES, _DEFAULT_GRACE_DAYS, _DEFAULT_GRACE_MINUTES, _DEFAULT_INTERVAL_DAYS, _DEFAULT_PROPAGATION_SECONDS, _MODE_SHARED, _MODE_SINGLE, _PENDING_KEYS, _SECONDS_PER_MINUTE, _as_bool, _as_number, _iso, _parse_iso, log
from . import hooks as _hooks


_SHARED_WARNED: set[str] = set()


_SHARED_WARN_GUARD = threading.Lock()


def _resolve_config_path(config_path=None) -> str:
    raw = config_path if config_path else _sc.get_security_config_path()
    # 解析 symlink 到真实文件：原子 replace 针对真实文件，避免把 symlink 替换成普通文件。
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(raw))))


def _read_config(path: str) -> tuple[dict, bool]:
    """读取权威安全配置：DB grape_t_security_keyring 优先，无行/不可用时回退文件。

    返回 (cfg, exists)。DB 行存在但解密失败时抛 RotationError（不静默用旧文件）。
    """
    state, db_cfg, _raw, err = _sc.get_db_security_snapshot()
    if state == "ok" and isinstance(db_cfg, dict):
        return db_cfg, True
    if state == "error":
        raise RotationError(f"security_keyring DB 配置不可用：{err}")
    if not os.path.exists(path):
        return {}, False
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise RotationError(f"读取 security 配置失败：{path}: {e}") from e
    try:
        cfg = json.loads(text)
    except Exception as e:
        raise RotationError(f"security 配置不是合法 JSON：{path}: {e}") from e
    if not isinstance(cfg, dict):
        raise RotationError(f"security 配置根必须是 JSON 对象：{path}")
    return cfg, True


def _llm_ticket_ttl_seconds() -> int:
    """默认/当前票据 TTL：统一调用 llm_ticket_ttl 单一实现。"""
    return llm_ticket_ttl_seconds()


def _rotation_warnings(policy: dict) -> list[str]:
    """不改配置的告警项：宽限覆盖不了默认票据 TTL 时提示（M-01/R-14）。"""
    warnings: list[str] = []
    llm = policy.get("domains", {}).get("llm_broker") or {}
    grace = float(llm.get("grace_seconds") or 0.0)
    ticket_ttl = _llm_ticket_ttl_seconds()
    if grace < ticket_ttl:
        warnings.append(
            f"llm_broker 宽限 {int(grace)}s 小于票据 TTL {ticket_ttl}s"
            "（RUNTIME_TASK_TIMEOUT+300）；旧票可能在 prune 后验签失败，"
            "请调大 grace_minutes（默认按票 TTL+5min 推导）或降低任务超时")
    return warnings


def _storage_is_db() -> bool:
    """当前轮换写路径是否走 DB 密钥环（mgmt 表 grape_t_security_keyring 行存在且可解密）。"""
    try:
        return _sc.get_security_storage() == "db"
    except Exception:  # noqa: BLE001
        return False


def _parse_domain_policy(domain: str, raw) -> dict:
    """解析单个域策略字段（缺失取默认；非法类型抛 RotationError）。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise RotationError(f"key_rotation.domains.{domain} 必须是对象")
    interval_days = _as_number(
        raw.get("interval_days"), f"key_rotation.domains.{domain}.interval_days",
        _DEFAULT_INTERVAL_DAYS)
    grace_days = None
    grace_minutes = None
    grace_ttl_error = ""
    if domain == "llm_broker":
        if raw.get("grace_minutes") is not None:
            grace_minutes = _as_number(
                raw.get("grace_minutes"), f"key_rotation.domains.{domain}.grace_minutes",
                _DEFAULT_GRACE_MINUTES, allow_zero=True)
            grace_seconds = grace_minutes * _SECONDS_PER_MINUTE
        elif raw.get("grace_days") is not None:
            grace_days = _as_number(
                raw.get("grace_days"), f"key_rotation.domains.{domain}.grace_days",
                _DEFAULT_GRACE_DAYS, allow_zero=True)
            grace_seconds = grace_days * 86400.0
        else:
            grace_minutes = llm_ticket_grace_default_minutes()
            grace_seconds = grace_minutes * _SECONDS_PER_MINUTE
        ttl = float(llm_ticket_ttl_seconds())
        if grace_seconds < ttl:
            grace_ttl_error = (
                f"key_rotation.domains.llm_broker 宽限 {grace_seconds:.0f}s 小于最大票据 TTL "
                f"{ttl:.0f}s：旧 key 会在在途票过期前被 prune 导致验签失败；请把 grace_minutes "
                f"调到 >= {llm_ticket_grace_min_minutes()}（或相应 grace_days），或把 "
                "RUNTIME_TASK_TIMEOUT 调整为与实际任务超时一致")
    else:
        if raw.get("grace_days") is not None:
            grace_days = _as_number(
                raw.get("grace_days"), f"key_rotation.domains.{domain}.grace_days",
                _DEFAULT_GRACE_DAYS, allow_zero=True)
            grace_seconds = grace_days * 86400.0
        elif raw.get("grace_minutes") is not None:
            grace_minutes = _as_number(
                raw.get("grace_minutes"), f"key_rotation.domains.{domain}.grace_minutes",
                _DEFAULT_GRACE_MINUTES, allow_zero=True)
            grace_seconds = grace_minutes * _SECONDS_PER_MINUTE
        else:
            grace_days = _DEFAULT_GRACE_DAYS
            grace_seconds = grace_days * 86400.0
    return {
        "enabled": _as_bool(raw.get("enabled"),
                            f"key_rotation.domains.{domain}.enabled", False),
        "interval_days": interval_days,
        "interval_seconds": interval_days * 86400.0,
        "grace_days": grace_days,
        "grace_minutes": grace_minutes,
        "grace_seconds": grace_seconds,
        "grace_ttl_error": grace_ttl_error,
    }


def _parse_rotation_policy(cfg: dict) -> dict:
    """解析并校验 key_rotation 策略；字段缺失取默认值（默认全局关闭）。"""
    block = cfg.get("key_rotation")
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise RotationError("security.json key_rotation 必须是对象")
    enabled = _as_bool(block.get("enabled"), "key_rotation.enabled", False)
    check_minutes = _as_number(
        block.get("check_interval_minutes"), "key_rotation.check_interval_minutes",
        _DEFAULT_CHECK_MINUTES)
    mode_raw = block.get("mode", "")
    mode_error = None
    if mode_raw is None or (isinstance(mode_raw, str) and not mode_raw.strip()):
        mode = ""
    elif isinstance(mode_raw, str) and mode_raw.strip() in (_MODE_SINGLE, _MODE_SHARED):
        mode = mode_raw.strip()
    else:
        mode = mode_raw
        mode_error = (
            f"key_rotation.mode 非法：{mode_raw!r}；"
            "仅支持 single_host / shared（空表示未声明）")
    propagation_seconds = _as_number(
        block.get("propagation_seconds"), "key_rotation.propagation_seconds",
        _DEFAULT_PROPAGATION_SECONDS, allow_zero=True)
    domains_raw = block.get("domains")
    if domains_raw is None:
        domains_raw = {}
    if not isinstance(domains_raw, dict):
        raise RotationError("key_rotation.domains 必须是对象")
    domains = {
        domain: _parse_domain_policy(domain, domains_raw.get(domain))
        for domain in DOMAINS
    }
    policy = {
        "enabled": enabled,
        "check_interval_minutes": check_minutes,
        "mode": mode,
        "mode_valid": mode_error is None,
        "mode_error": mode_error,
        "propagation_seconds": propagation_seconds,
        "domains": domains,
    }
    policy["warnings"] = _rotation_warnings(policy)
    return policy


def _auto_mode_error(policy: dict) -> str | None:
    """自动轮换的 mode 校验：未声明/非法时返回错误（enabled=false 不报错）。"""
    if not policy.get("enabled"):
        return None
    if not policy.get("mode_valid", False):
        return policy.get("mode_error") or "key_rotation.mode 非法"
    if policy.get("mode") == "":
        return ("key_rotation.enabled=true 但 key_rotation.mode 未声明；"
                "自动轮换不执行（请显式配置 single_host 或 shared）")
    return None


def _manual_mode_error(policy: dict) -> str | None:
    """手动轮换/prune 的 mode 校验：未声明允许（单机原子），非法枚举报错。"""
    if not policy.get("mode_valid", False):
        return policy.get("mode_error") or "key_rotation.mode 非法"
    return None


def _rotation_armed(policy: dict) -> bool:
    return bool(policy.get("enabled") and policy.get("mode_valid")
                and policy.get("mode") in (_MODE_SINGLE, _MODE_SHARED))


def _is_shared(policy: dict) -> bool:
    return bool(policy.get("mode_valid") and policy.get("mode") == _MODE_SHARED)


def _ensure_policy_mode_unchanged(cfg: dict, initial_policy: dict, *,
                                  for_auto: bool, action: str) -> dict:
    """锁内重读后校验 mode：变为 shared/非法/其它值即中止，不得按旧分支无 leader 写。"""
    policy_now = _parse_rotation_policy(cfg)
    mode_err = _auto_mode_error(policy_now) if for_auto else _manual_mode_error(policy_now)
    if mode_err:
        raise RotationError(mode_err)
    if (not policy_now.get("mode_valid")
            or policy_now.get("mode") != initial_policy.get("mode")):
        raise RotationError(
            f"配置 key_rotation.mode 在加锁后发生变化"
            f"（{initial_policy.get('mode')!r} -> {policy_now.get('mode')!r}）；"
            f"本次未{action}，请重试（shared 需先绑定 kernel ports 并获取 leader 锁）")
    if for_auto and bool(policy_now.get("enabled")) != bool(initial_policy.get("enabled")):
        raise RotationError(
            "配置 key_rotation.enabled 在加锁后发生变化；本次未写入，请重试")
    return policy_now


def _warn_once(key: str, message: str) -> None:
    """同类配置告警每进程只打一次，避免调度循环刷日志。"""
    with _SHARED_WARN_GUARD:
        if key in _SHARED_WARNED:
            return
        _SHARED_WARNED.add(key)
    log.warning(message)


def _shared_backend_warning(policy: dict) -> str:
    """shared 模式的跨实例安全边界提示（不阻断，供状态/CLI/日志显式暴露）。

    ``mode=shared`` 的 leader 互斥由 ``src.kernel.lock``（分布式锁表）承担，
    只有在跨实例共享同一个 MySQL 库时才成立；SQLite/本地库下锁退化为本机
    文件，多主机同时开启会各自成为 leader 并写各自配置。这里做检测与告警，
    不擅自改变运维选择（单机多进程 SQLite 仍是合理场景）。
    """
    if not (_is_shared(policy) or _hooks.storage_is_db()):
        return ""
    try:
        from src.kernel.mysql_compat import get_db_backend
        backend = str(get_db_backend() or "").lower() or "unknown"
    except Exception:  # noqa: BLE001 - 检测失败按未知处理并告警
        backend = "unknown"
    if backend == "mysql":
        return ""
    return (
        "key_rotation.mode=shared 依赖跨实例共享 DB（distributed_locks）做 leader 互斥，"
        f"但当前 DB backend={backend}（非共享 MySQL）：多主机部署下 leader 锁失效，"
        "会各自成为 leader 并写本机 security.json。多主部署必须先让所有签发/验签方"
        "共享同一份 security.json 与同一个 MySQL 库；未就绪前请保持 "
        "key_rotation.enabled=false（多主 4 台尤其如此）。"
    )


def _secret_keys_raw(cfg: dict, domain: str) -> str:
    """取域块 secret_keys 原始串（未配置返回 ""）；块/字段类型异常抛 RotationError。"""
    block = cfg.get(domain)
    if block is None:
        return ""
    if not isinstance(block, dict):
        raise RotationError(f"{domain} 配置块必须是对象")
    raw = block.get("secret_keys")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise RotationError(f"{domain}.secret_keys 必须是字符串")
    return raw.strip()


def _read_retire_after(block: dict, domain: str) -> dict[str, datetime]:
    raw = block.get("retire_after")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RotationError(f"{domain}.retire_after 必须是对象（kid→ISO UTC）")
    out: dict[str, datetime] = {}
    for kid, value in raw.items():
        if not isinstance(kid, str) or not kid.strip():
            raise RotationError(f"{domain}.retire_after 的 kid 必须是非空字符串")
        out[kid.strip()] = _parse_iso(value, f"{domain}.retire_after[{kid}]")
    return out


def _read_last_rotated(block: dict, domain: str) -> datetime | None:
    value = block.get("last_rotated_at")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _parse_iso(value, f"{domain}.last_rotated_at")


def _read_pending(block: dict, domain: str, pool: dict[str, str],
                  current: str) -> dict:
    """解析 shared 两阶段的 pending 运行态；不抛错，非法状态放在 error/invalid。"""
    result = {
        "kid": None,
        "since": None,
        "since_raw": None,
        "old_kid": None,
        "error": None,
        "invalid": False,
    }
    raw_kid = block.get("pending_kid")
    raw_since = block.get("pending_since")
    raw_old = block.get("pending_old_kid")
    kid = raw_kid.strip() if isinstance(raw_kid, str) and raw_kid.strip() else None
    old = raw_old.strip() if isinstance(raw_old, str) and raw_old.strip() else None
    kid_present = raw_kid is not None and not (isinstance(raw_kid, str) and not raw_kid.strip())
    since_present = raw_since is not None and not (
        isinstance(raw_since, str) and not raw_since.strip())
    old_present = raw_old is not None and not (isinstance(raw_old, str) and not raw_old.strip())
    if not (kid_present or since_present or old_present):
        return result
    result["kid"] = kid if isinstance(raw_kid, str) else None
    result["since_raw"] = raw_since if isinstance(raw_since, str) else None
    result["old_kid"] = old if isinstance(raw_old, str) else None
    error = None
    since = None
    if kid_present and not isinstance(raw_kid, str):
        error = f"{domain}.pending_kid 必须是字符串"
    elif since_present and not isinstance(raw_since, str):
        error = f"{domain}.pending_since 必须是字符串"
    elif old_present and not isinstance(raw_old, str):
        error = f"{domain}.pending_old_kid 必须是字符串"
    elif not (kid_present and since_present):
        error = f"{domain} pending 状态不完整（需同时有 pending_kid 与 pending_since）"
    if error is None:
        try:
            since = _parse_iso(raw_since, f"{domain}.pending_since")
        except RotationError as e:
            error = str(e)
    result["since"] = since
    if error is None:
        if kid not in pool:
            error = f"{domain}.pending_kid 不在 {domain}.secret_keys 中：{kid!r}"
        elif current == kid:
            error = f"{domain}.kid_current 已是 pending_kid：{kid!r}（pending 状态不一致）"
        elif old is not None and current != old:
            error = (f"{domain}.kid_current 已被修改：stage 时为 {old!r}，"
                     f"当前为 {current!r}（拒绝切换）")
    result["error"] = error
    result["invalid"] = error is not None
    return result


def _set_pending(block: dict, kid: str, since: datetime, old_kid: str) -> None:
    block["pending_kid"] = kid
    block["pending_since"] = _iso(since)
    block["pending_old_kid"] = old_kid


def _clear_pending(block: dict) -> None:
    for key in _PENDING_KEYS:
        block.pop(key, None)


def _pending_since_iso(pending: dict) -> str | None:
    if pending.get("since") is not None:
        return _iso(pending["since"])
    raw = pending.get("since_raw")
    return raw if isinstance(raw, str) else None


def _read_domain_state(block: dict, domain: str) -> dict | None:
    """读取域密钥状态；未配置池返回 None；结构/字段非法抛 RotationError。"""
    raw = block.get("secret_keys")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise RotationError(f"{domain}.secret_keys 必须是字符串")
    if not raw.strip():
        return None
    pool, err = _sc.parse_secret_pool(raw, f"{domain}.secret_keys")
    if err:
        raise RotationError(f"{domain} 密钥池配置非法：{err}")
    current = block.get("kid_current")
    if current is None:
        current = ""
    if not isinstance(current, str):
        raise RotationError(f"{domain}.kid_current 必须是字符串")
    current = current.strip()
    if not current or current not in pool:
        raise RotationError(
            f"{domain}.kid_current 未配置或不在 {domain}.secret_keys 中："
            "轮换池必须显式指定当前签发 kid")
    return {
        "pool": pool,
        "current": current,
        "retire": _read_retire_after(block, domain),
        "last": _read_last_rotated(block, domain),
        "pending": _read_pending(block, domain, pool, current),
    }


def _write_domain_fields(block: dict, pool: dict[str, str], current: str,
                         retire: dict[str, datetime], *, touch_retire: bool = True) -> None:
    block["secret_keys"] = ",".join(f"{kid}:{secret}" for kid, secret in pool.items())
    block["kid_current"] = current
    if touch_retire:
        block["retire_after"] = {kid: _iso(dt) for kid, dt in retire.items()}


def _cleanup_pending_state(block: dict, domain: str, state: dict,
                           *, extra_kids: tuple[str | None, ...] = ()) -> list[str]:
    """清 pending 时删除孤儿 staged key（非 current）并清其 retire_after，返回被删 kid。"""
    pending = state["pending"]
    current = state["current"]
    pool = state["pool"]
    retire = state["retire"]
    orphans: list[str] = []
    for kid in (pending.get("kid"), *extra_kids):
        if (isinstance(kid, str) and kid and kid in pool and kid != current
                and kid not in orphans):
            orphans.append(kid)
    for kid in orphans:
        pool.pop(kid, None)
        retire.pop(kid, None)
    if orphans:
        _write_domain_fields(
            block, pool, current, retire,
            touch_retire=bool(retire) or "retire_after" in block)
    _clear_pending(block)
    return orphans


def _collect_known_secrets(cfg: dict) -> set[str]:
    """收集生成新 secret 时必须避开的现有材料（所有域池 + env JWT/ADMIN/LLM secret）。"""
    known: set[str] = set()
    for domain in DOMAINS:
        block = cfg.get(domain)
        if not isinstance(block, dict):
            continue
        raw = block.get("secret_keys")
        if not isinstance(raw, str) or not raw.strip():
            continue
        pool, err = _sc.parse_secret_pool(raw, f"{domain}.secret_keys")
        if not err:
            known.update(pool.values())
    for env_name in ENV_SECRET_NAMES.values():
        raw_env = os.environ.get(env_name, "") or ""
        for value in (raw_env, raw_env.strip()):
            if value:
                known.add(value)
    return known
