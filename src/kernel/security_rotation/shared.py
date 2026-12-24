"""security_rotation.shared — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import copy
import hashlib
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

from .contract import DOMAINS, RotationError, _LEADER_LOCAL_GUARD, _LEADER_LOCAL_LOCKS, _LEADER_LOCK_PREFIX, _LEADER_TTL_MARGIN_SECONDS, _LEADER_TTL_MIN_SECONDS, log
from .plan import _combine_stage_finalize, _shared_finalize_after_stage, _shared_plan, _validate_write_config
from .policy import _ensure_policy_mode_unchanged
from .storage import _file_lock, _write_config_atomic
from . import hooks as _hooks


def _leader_lock_key(config_path: str) -> str:
    """leader 锁 key：DB 密钥环模式用固定 key；文件模式用配置真实路径 sha256。"""
    if _hooks.storage_is_db():
        return _LEADER_LOCK_PREFIX + "db"
    real = os.path.realpath(os.path.abspath(config_path))
    return _LEADER_LOCK_PREFIX + hashlib.sha256(real.encode("utf-8")).hexdigest()


def _leader_lock_ttl(policy: dict) -> int:
    """leader 锁 TTL：覆盖本轮所有启用域的串行传播等待，下限 120s。

    ``run_due_rotations`` 在 shared 模式下逐域 stage → 等待 → finalize，总等待约
    ``启用域数 × propagation_seconds``；TTL 必须把该等待纳入，否则多域且传播时间
    较长时锁会在本轮结束前过期，另一个实例可能并发进入。按启用域数保守放大；
    额外 60s 覆盖读写/DB 抖动。
    """
    propagation = max(0.0, float(policy.get("propagation_seconds", 0) or 0))
    domains = policy.get("domains") or {}
    enabled = sum(1 for name in DOMAINS
                  if isinstance(domains.get(name), dict) and domains[name].get("enabled"))
    return max(
        _LEADER_TTL_MIN_SECONDS,
        int(propagation * max(1, enabled)) + _LEADER_TTL_MARGIN_SECONDS,
    )


def _get_leader_local_lock(key: str) -> threading.Lock:
    with _LEADER_LOCAL_GUARD:
        lock = _LEADER_LOCAL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LEADER_LOCAL_LOCKS[key] = lock
        return lock


def _is_port_not_bound(exc: Exception) -> bool:
    """识别 kernel port 未绑定/装配不完整（含被包装成 RuntimeError/AttributeError 的文案）。"""
    try:
        from src.kernel.ports._base import PortNotBound
    except Exception:  # noqa: BLE001 - 端口类型不可用时退回文案判断
        PortNotBound = None  # type: ignore[assignment]
    if PortNotBound is not None and isinstance(exc, PortNotBound):
        return True
    text = str(exc or "")
    if "kernel port" in text and "is not bound" in text:
        return True
    # contracts_wiring Aggregate 解析不到符号：端口候选未装配/依赖缺失，同属装配错误
    return "not found in any port candidate" in text


def _no_leader_meta(*, required: bool = False, key: str | None = None,
                    ttl: int | None = None, skipped: str | None = None) -> dict:
    meta = {
        "required": bool(required),
        "acquired": False,
        "key": key,
        "ttl": ttl,
        "released": False,
        "error": None,
    }
    if skipped is not None:
        meta["skipped"] = skipped
    return meta


@contextmanager
def _leader_lease(config_path: str, policy: dict):
    """shared 模式 leader 会话：本机线程锁 + 跨实例 DB 锁。

    抢不到/DB 异常按 fail-safe 跳过（只告警）；但 kernel port 未绑定属于装配
    /调用路径错误，必须抛 RotationError（不得伪装成 leader busy 静默成功）。
    """
    key = _leader_lock_key(config_path)
    ttl = _leader_lock_ttl(policy)
    meta = _no_leader_meta(required=True, key=key, ttl=ttl)
    local = _get_leader_local_lock(key)
    if not local.acquire(blocking=False):
        meta["error"] = "leader lock busy (local)"
        log.warning(f"security rotation: leader lock unavailable for {key}: {meta['error']}")
        try:
            yield meta
        finally:
            pass
        return
    try:
        acquired = False
        try:
            acquired = bool(_hooks.acquire_lock(key, ttl=ttl))
        except Exception as e:  # noqa: BLE001 - DB 故障 fail-safe；PortNotBound 属装配错误
            if _is_port_not_bound(e):
                meta["error"] = f"kernel port unbound: {e}"
                log.error(
                    f"security rotation: leader 锁不可用，kernel ports 未绑定/装配不完整：{e}")
                raise RotationError(
                    f"leader 锁不可用：{e}；kernel ports 未绑定或装配不完整，"
                    "请先绑定/修复 kernel ports（src.api.contracts_wiring.ensure_bound）后重试"
                ) from e
            meta["error"] = f"{type(e).__name__}: {e}"
        if not acquired:
            if meta["error"] is None:
                meta["error"] = "leader lock busy"
            log.warning(
                f"security rotation: leader lock unavailable for {key} ttl={ttl}: {meta['error']}")
            yield meta
            return
        meta["acquired"] = True
        try:
            yield meta
        finally:
            try:
                _hooks.release_lock(key)
                meta["released"] = True
            except Exception as e:  # noqa: BLE001 - 锁到期自动释放
                meta["error"] = f"release failed: {type(e).__name__}: {e}"
                log.warning(f"security rotation: leader lock release failed for {key}: {e}")
    finally:
        local.release()


def _shared_execute_domain(path: str, domain: str, now: datetime, policy: dict,
                           op: str, *, dry_run: bool = False) -> dict:
    """在 leader 已持有（非 dry-run）前提下执行单域 shared 自动/手动/prune。

    dry_run 不写、不等待、不加锁；仅读文件并输出阶段计划。
    """
    propagation = float(policy["propagation_seconds"])
    if dry_run:
        cfg, exists = _hooks.read_config(path)
        if not exists:
            raise RotationError(f"security 配置不存在：{path}")
        _ensure_policy_mode_unchanged(
            cfg, policy, for_auto=(op == "auto"), action="规划")
        work = copy.deepcopy(cfg)
        kind, info, err = _shared_plan(work, domain, now, policy, op)
        if kind == "pending_invalid":
            raise RotationError(err or f"{domain} pending 状态非法")
        if kind == "stage":
            finalize_at = now + timedelta(seconds=propagation)
            fkind, finfo, ferr = _shared_finalize_after_stage(
                work, domain, finalize_at, policy,
                expected_kid=info.get("new_kid"))
            if fkind != "finalize" or finfo is None:
                raise RotationError(ferr or f"{domain} pending 校验失败")
            info = _combine_stage_finalize(info, finfo, dry_run=True)
        info.update(applied=False, backup_path=None, reload_error="")
        return info

    if op == "prune":
        with _file_lock(path):
            cfg, exists = _hooks.read_config(path)
            if not exists:
                raise RotationError(f"security 配置不存在：{path}")
            _ensure_policy_mode_unchanged(cfg, policy, for_auto=False, action="写入")
            work = copy.deepcopy(cfg)
            kind, info, err = _shared_plan(work, domain, now, policy, op)
            if kind == "pending_invalid":
                _validate_write_config(work, [domain])
                _write_config_atomic(path, work)
                raise RotationError(err or f"{domain} pending 状态非法")
            if info.get("changed"):
                _validate_write_config(work, [domain])
                backup_path, reload_error = _write_config_atomic(path, work)
                info.update(applied=True, backup_path=backup_path,
                            reload_error=reload_error)
        return info

    with _file_lock(path):
        cfg, exists = _hooks.read_config(path)
        if not exists:
            raise RotationError(f"security 配置不存在：{path}")
        _ensure_policy_mode_unchanged(
            cfg, policy, for_auto=(op == "auto"), action="写入")
        work = copy.deepcopy(cfg)
        kind, info, err = _shared_plan(work, domain, now, policy, op)
        if kind == "pending_invalid":
            _validate_write_config(work, [domain])
            _write_config_atomic(path, work)
            raise RotationError(err or f"{domain} pending 状态非法")
        if kind != "stage":
            if info.get("changed"):
                _validate_write_config(work, [domain])
                backup_path, reload_error = _write_config_atomic(path, work)
                info.update(applied=True, backup_path=backup_path,
                            reload_error=reload_error)
            else:
                info.update(applied=False, backup_path=None, reload_error="")
            return info
        stage_info = dict(info)
        _validate_write_config(work, [domain])
        _stage_backup, stage_reload = _write_config_atomic(path, work)
    # 阶段1 已落盘；释放文件锁、继续持有 leader，等待传播。
    _hooks.sleep(propagation)
    finalize_at = now + timedelta(seconds=propagation)
    with _file_lock(path):
        cfg2, exists2 = _hooks.read_config(path)
        if not exists2:
            raise RotationError(f"security 配置不存在：{path}")
        _ensure_policy_mode_unchanged(
            cfg2, policy, for_auto=(op == "auto"), action="写入")
        work2 = copy.deepcopy(cfg2)
        fkind, finfo, ferr = _shared_finalize_after_stage(
            work2, domain, finalize_at, policy,
            expected_kid=stage_info.get("new_kid"))
        if fkind == "pending_invalid":
            _validate_write_config(work2, [domain])
            _write_config_atomic(path, work2)
            raise RotationError(ferr or f"{domain} pending 状态非法")
        if fkind != "finalize" or finfo is None:
            raise RotationError(ferr or f"{domain} pending 已消失，拒绝切换")
        _validate_write_config(work2, [domain])
        backup_path, reload_error = _write_config_atomic(path, work2)
    combined = _combine_stage_finalize(stage_info, finfo, dry_run=False)
    combined.update(
        applied=True,
        backup_path=backup_path,
        reload_error="; ".join(x for x in (stage_reload, reload_error) if x),
    )
    return combined
