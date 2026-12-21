"""security_rotation.engine — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import copy
import time
from functools import wraps
from datetime import datetime

from .contract import DOMAINS, RotationError, _coerce_now, _iso, log
from .policy import _auto_mode_error, _ensure_policy_mode_unchanged, _is_shared, _manual_mode_error, _parse_rotation_policy, _read_domain_state, _resolve_config_path, _secret_keys_raw, _shared_backend_warning, _warn_once
from .plan import _base_domain_info, _plan_prune_for_cfg, _plan_rotate_for_cfg, _plan_run_due, _shared_auto_has_work, _shared_leader_skip_details, _shared_plan, _validate_write_config
from .storage import _file_lock, _write_config_atomic
from .shared import _leader_lease, _leader_lock_key, _leader_lock_ttl, _no_leader_meta, _shared_execute_domain
from .results import _prune_result, _rotate_result, _run_due_result
from . import hooks as _hooks


def _metrics_outcome(result: dict, info: dict | None = None) -> str:
    """按单域明细与顶层结果合并判定指标 outcome。

    single_host 文件存储自动轮换的 `applied` 只在顶层结果，逐域明细没有该字段；
    必须合并顶层 `applied`/`dry_run`，否则默认路径永远记成 planned。
    """
    top = result if isinstance(result, dict) else {}
    detail = info if isinstance(info, dict) and info else top
    action = str(detail.get("action") or top.get("action") or "noop")
    if action == "skipped":
        return "skipped"
    changed = bool(detail.get("changed", top.get("changed")))
    if not changed:
        return "noop"
    dry_run = bool(top.get("dry_run")) or bool(detail.get("dry_run"))
    applied = bool(detail.get("applied")) or bool(top.get("applied"))
    if applied and not dry_run:
        return "applied"
    return "planned"


def _instrument_rotation(operation: str):
    """统一接入 Metrics / Tempo span / Feature profile / 审计（不含密钥材料）。"""
    from src.kernel import security_audit as _audit
    from src.kernel import security_rotation_metrics as _rot_metrics
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    def _decorator(fn):
        @wraps(fn)
        def _wrapped(*args, **kwargs):
            domain = kwargs.get("domain")
            if domain is None and args and isinstance(args[0], str):
                domain = args[0]
            trigger = str(kwargs.get("trigger") or "manual")
            started = time.monotonic()
            try:
                with feature_span(f"security_rotation.{operation}", {
                    "operation": operation,
                    "domain": domain or "all",
                    "trigger": trigger,
                }) as span:
                    with feature_profile({
                        "feature": "security_rotation",
                        "operation": operation,
                        "domain": domain or "all",
                    }):
                        result = fn(*args, **kwargs)
                        if span is not None and isinstance(result, dict):
                            for key in ("applied", "changed", "dry_run", "mode"):
                                try:
                                    span.set_attribute(
                                        f"rotation.{key}", str(result.get(key)))
                                except Exception:
                                    pass
                        _rot_metrics.record_duration(
                            operation, domain or "all", time.monotonic() - started)
                        if isinstance(result, dict):
                            domains = []
                            if operation == "run_due":
                                domains = list(DOMAINS)
                            else:
                                domains = [domain or "all"]
                            for d in domains:
                                detail = ((result.get("domains") or {}).get(d)
                                          or result)
                                outcome = _metrics_outcome(result, detail)
                                mode = result.get("mode") or "manual"
                                _rot_metrics.record_run(d, operation, outcome, mode)
                                pruned = list(detail.get("pruned") or [])
                                if not result.get("dry_run"):
                                    if operation == "prune" or pruned:
                                        _rot_metrics.record_pruned_count(d, len(pruned))
                                    _bp = detail.get("backup_path") or result.get("backup_path")
                                    _backup_name = (_bp.replace("\\", "/").rsplit("/", 1)[-1]
                                                    if _bp else "")
                                    _audit.emit("security_key_rotation", {
                                        "operation": operation,
                                        "domain": d,
                                        "trigger": trigger,
                                        "outcome": outcome,
                                        "mode": mode,
                                        "applied": bool(detail.get("applied", result.get("applied"))),
                                        "changed": bool(detail.get("changed", result.get("changed"))),
                                        "old_kid": detail.get("old_kid"),
                                        "new_kid": detail.get("new_kid"),
                                        "pruned_count": len(pruned),
                                        "pruned_kids": pruned[:20],
                                        "backup_name": _backup_name,
                                        "at": _iso(_coerce_now(None)),
                                    })
                        return result
            except Exception as e:
                _rot_metrics.record_duration(
                    operation, domain or "all", time.monotonic() - started)
                _rot_metrics.record_error(operation, e)
                _audit.emit("security_key_rotation_error", {
                    "operation": operation,
                    "domain": domain or "all",
                    "trigger": trigger,
                    "error_type": type(e).__name__,
                })
                raise
        return _wrapped
    return _decorator


def _validate_domain(domain: str) -> None:
    if domain not in DOMAINS:
        raise RotationError(
            f"未知轮换域：{domain!r}（支持 {'/'.join(DOMAINS)}）")


def _validate_rotate_target(cfg: dict, domain: str) -> None:
    """手动轮换前置校验：未配池/非法 state 在抢 leader 前报错（shared 也适用）。"""
    block = cfg.get(domain)
    if block is None:
        raise RotationError(
            f"{domain} 未配置 config 轮换池（{domain}.secret_keys）："
            "env 回退域不自动转池，手动轮换也要求先配置轮换池")
    if not isinstance(block, dict):
        raise RotationError(f"{domain} 配置块必须是对象")
    if not _secret_keys_raw(cfg, domain):
        raise RotationError(
            f"{domain} 未配置 config 轮换池（{domain}.secret_keys）："
            "env 回退域不自动转池，手动轮换也要求先配置轮换池")
    if _read_domain_state(block, domain) is None:
        raise RotationError(
            f"{domain} 未配置 config 轮换池（{domain}.secret_keys）："
            "env 回退域不自动转池，手动轮换也要求先配置轮换池")


@_instrument_rotation("rotate")
def rotate_domain(domain: str, now=None, dry_run: bool = False,
                  config_path=None, trigger: str = "manual") -> dict:
    """显式轮换：shared 走 leader+两阶段；single_host/未声明(manual) 走本地原子。"""
    _validate_domain(domain)
    path = _resolve_config_path(config_path)
    now_dt = _coerce_now(now)
    cfg, exists = _hooks.read_config(path)
    if not exists:
        raise RotationError(f"security 配置不存在：{path}")
    policy = _parse_rotation_policy(cfg)
    mode_err = _manual_mode_error(policy)
    if mode_err:
        raise RotationError(mode_err)
    mode = policy["mode"]
    propagation = policy["propagation_seconds"]
    if _is_shared(policy) or _hooks.storage_is_db():
        _validate_rotate_target(cfg, domain)
        key = _leader_lock_key(path)
        ttl = _leader_lock_ttl(policy)
        if dry_run:
            leader = _no_leader_meta(required=True, key=key, ttl=ttl, skipped="dry_run")
            info = _shared_execute_domain(
                path, domain, now_dt, policy, "rotate", dry_run=True)
            return _rotate_result(
                path, domain, now_dt, True, info, applied=False,
                backup_path=None, reload_error="", mode=mode, leader=leader,
                propagation_seconds=propagation)
        with _leader_lease(path, policy) as meta:
            if not meta["acquired"]:
                info = _base_domain_info(
                    domain, action="skipped", skipped_reason="leader_unavailable")
                return _rotate_result(
                    path, domain, now_dt, False, info, applied=False,
                    backup_path=None, reload_error="", mode=mode,
                    leader=dict(meta), propagation_seconds=propagation)
            info = _shared_execute_domain(
                path, domain, now_dt, policy, "rotate", dry_run=False)
        return _rotate_result(
            path, domain, now_dt, False, info,
            applied=bool(info.get("applied")),
            backup_path=info.get("backup_path"),
            reload_error=info.get("reload_error") or "", mode=mode,
            leader=meta, propagation_seconds=propagation)
    work, info = _plan_rotate_for_cfg(cfg, domain, now_dt, policy)
    leader = _no_leader_meta(required=False)
    if dry_run:
        return _rotate_result(path, domain, now_dt, True, info,
                              applied=False, backup_path=None, reload_error="",
                              mode=mode, leader=leader,
                              propagation_seconds=propagation)
    with _file_lock(path):
        cfg2, exists2 = _hooks.read_config(path)
        if not exists2:
            raise RotationError(f"security 配置不存在：{path}")
        if cfg2 != cfg:
            policy2 = _ensure_policy_mode_unchanged(
                cfg2, policy, for_auto=False, action="写入")
            work, info = _plan_rotate_for_cfg(cfg2, domain, now_dt, policy2)
            propagation = policy2["propagation_seconds"]
        backup_path, reload_error = _write_config_atomic(path, work)
    return _rotate_result(path, domain, now_dt, False, info,
                          applied=True, backup_path=backup_path,
                          reload_error=reload_error, mode=mode,
                          leader=leader, propagation_seconds=propagation)


@_instrument_rotation("prune")
def prune_domain(domain: str, now=None, dry_run: bool = False,
                 config_path=None, trigger: str = "manual") -> dict:
    """删除 retire_after<=now 且非 current 的 key；shared 下先抢 leader。"""
    _validate_domain(domain)
    path = _resolve_config_path(config_path)
    now_dt = _coerce_now(now)
    cfg, exists = _hooks.read_config(path)
    if not exists:
        raise RotationError(f"security 配置不存在：{path}")
    policy = _parse_rotation_policy(cfg)
    mode_err = _manual_mode_error(policy)
    if mode_err:
        raise RotationError(mode_err)
    mode = policy["mode"]
    propagation = policy["propagation_seconds"]
    if _is_shared(policy) or _hooks.storage_is_db():
        key = _leader_lock_key(path)
        ttl = _leader_lock_ttl(policy)
        if dry_run:
            leader = _no_leader_meta(required=True, key=key, ttl=ttl, skipped="dry_run")
            info = _shared_execute_domain(
                path, domain, now_dt, policy, "prune", dry_run=True)
            return _prune_result(
                path, domain, now_dt, True, info, applied=False,
                backup_path=None, reload_error="", mode=mode, leader=leader,
                propagation_seconds=propagation)
        # R-17：只读预检无变更（无到期 key / 未配置池）时直接 no-op，不抢 leader、不建锁文件。
        pre_work = copy.deepcopy(cfg)
        pre_kind, pre_info, _pre_err = _shared_plan(
            pre_work, domain, now_dt, policy, "prune")
        if pre_kind == "done" and not pre_info.get("changed"):
            leader = _no_leader_meta(
                required=False, key=key, ttl=ttl, skipped="noop")
            return _prune_result(
                path, domain, now_dt, False, pre_info, applied=False,
                backup_path=None, reload_error="", mode=mode, leader=leader,
                propagation_seconds=propagation)
        with _leader_lease(path, policy) as meta:
            if not meta["acquired"]:
                info = _base_domain_info(
                    domain, action="skipped", skipped_reason="leader_unavailable")
                return _prune_result(
                    path, domain, now_dt, False, info, applied=False,
                    backup_path=None, reload_error="", mode=mode,
                    leader=dict(meta), propagation_seconds=propagation)
            info = _shared_execute_domain(
                path, domain, now_dt, policy, "prune", dry_run=False)
        return _prune_result(
            path, domain, now_dt, False, info,
            applied=bool(info.get("applied")),
            backup_path=info.get("backup_path"),
            reload_error=info.get("reload_error") or "", mode=mode,
            leader=meta, propagation_seconds=propagation)
    work, info = _plan_prune_for_cfg(cfg, domain, now_dt)
    leader = _no_leader_meta(required=False)
    if not info.get("changed"):
        return _prune_result(path, domain, now_dt, dry_run, info,
                             applied=False, backup_path=None, reload_error="",
                             mode=mode, leader=leader,
                             propagation_seconds=propagation)
    if dry_run:
        return _prune_result(path, domain, now_dt, True, info,
                             applied=False, backup_path=None, reload_error="",
                             mode=mode, leader=leader,
                             propagation_seconds=propagation)
    with _file_lock(path):
        cfg2, exists2 = _hooks.read_config(path)
        if not exists2:
            raise RotationError(f"security 配置不存在：{path}")
        if cfg2 != cfg:
            policy2 = _ensure_policy_mode_unchanged(
                cfg2, policy, for_auto=False, action="写入")
            work, info = _plan_prune_for_cfg(cfg2, domain, now_dt)
            propagation = policy2["propagation_seconds"]
            if not info.get("changed"):
                return _prune_result(path, domain, now_dt, False, info,
                                     applied=False, backup_path=None,
                                     reload_error="", mode=mode, leader=leader,
                                     propagation_seconds=propagation)
        backup_path, reload_error = _write_config_atomic(path, work)
    return _prune_result(path, domain, now_dt, False, info,
                         applied=True, backup_path=backup_path,
                         reload_error=reload_error, mode=mode, leader=leader,
                         propagation_seconds=propagation)


def _run_due_shared(path: str, cfg: dict, now_dt: datetime, dry_run: bool,
                    policy: dict, exists: bool) -> dict:
    mode = policy["mode"]
    propagation = policy["propagation_seconds"]
    key = _leader_lock_key(path)
    ttl = _leader_lock_ttl(policy)
    if dry_run:
        leader = _no_leader_meta(required=True, key=key, ttl=ttl, skipped="dry_run")
        details: dict[str, dict] = {}
        changed = False
        for domain in DOMAINS:
            info = _shared_execute_domain(
                path, domain, now_dt, policy, "auto", dry_run=True)
            details[domain] = info
            changed = changed or bool(info.get("changed"))
        return _run_due_result(
            path, now_dt, True, details, changed, exists, mode=mode,
            propagation_seconds=propagation, leader=leader)
    if not exists:
        details = {d: _base_domain_info(
            d, action="skipped", skipped_reason="global_disabled") for d in DOMAINS}
        return _run_due_result(
            path, now_dt, False, details, False, False, mode=mode,
            propagation_seconds=propagation, leader=_no_leader_meta())
    if not _shared_auto_has_work(cfg, policy, now_dt):
        leader = _no_leader_meta(
            required=False, key=key, ttl=ttl, skipped="no_work")
        details = {}
        changed = False
        for domain in DOMAINS:
            info = _shared_execute_domain(
                path, domain, now_dt, policy, "auto", dry_run=True)
            details[domain] = info
            changed = changed or bool(info.get("changed"))
        if not changed:
            return _run_due_result(
                path, now_dt, False, details, changed, exists, mode=mode,
                propagation_seconds=propagation, leader=leader)
        # 预检后配置被其他写者改成有到期动作：落入 leader 路径重新规划/执行。
    with _leader_lease(path, policy) as meta:
        if not meta["acquired"]:
            details = _shared_leader_skip_details(cfg, policy)
            return _run_due_result(
                path, now_dt, False, details, False, exists, mode=mode,
                propagation_seconds=propagation, leader=dict(meta))
        details = {}
        changed = False
        applied = False
        domain_errors: list[str] = []
        for domain in DOMAINS:
            try:
                info = _shared_execute_domain(
                    path, domain, now_dt, policy, "auto", dry_run=False)
            except Exception as e:  # noqa: BLE001 - 单域失败不阻断其它域，收尾统一报错
                msg = f"{type(e).__name__}: {e}"
                domain_errors.append(f"{domain}: {msg}")
                details[domain] = _base_domain_info(
                    domain, action="error", error=msg)
                log.warning(
                    f"security rotation: shared domain {domain} failed (continue other domains): {e}")
                continue
            details[domain] = info
            changed = changed or bool(info.get("changed"))
            applied = applied or bool(info.get("applied"))
        if domain_errors:
            # 其它域已在本轮完成；错误合并上抛保持 fail-loud（CLI 非 0 / 调度告警）
            raise RotationError("; ".join(domain_errors))
    backups = [details[d].get("backup_path") for d in DOMAINS
               if details[d].get("backup_path")]
    reload_errors = [details[d].get("reload_error") for d in DOMAINS
                     if details[d].get("reload_error")]
    backup_path = backups[-1] if backups else None
    reload_error = "; ".join(dict.fromkeys(reload_errors))
    return _run_due_result(
        path, now_dt, False, details, changed, exists, applied=applied,
        backup_path=backup_path, reload_error=reload_error, mode=mode,
        propagation_seconds=propagation, leader=meta)


@_instrument_rotation("run_due")
def run_due_rotations(now=None, dry_run: bool = False, config_path=None,
                      trigger: str = "manual") -> dict:
    """执行到期轮换 + prune（仅全局+域 enabled 且已配置 config 池的域）。

    - 首轮无 last_rotated_at：只写基线，不立即轮换；
    - 到期：single_host 原子轮换；shared 先 stage pending，传播等待后 finalize；
    - 未到期/无到期旧 key：不改文件（不写备份、不建锁文件）；
    - enabled=true 但 mode 未声明/非法：报错不写；enabled=false：全跳过；
    - dry_run：返回将要发生的变更/阶段计划，不写文件、不加锁、不等待。
    """
    path = _resolve_config_path(config_path)
    now_dt = _coerce_now(now)
    cfg, exists = _hooks.read_config(path)
    policy = _parse_rotation_policy(cfg)
    mode = policy["mode"]
    propagation = policy["propagation_seconds"]
    if not policy["enabled"]:
        details = {d: _base_domain_info(
            d, action="skipped", skipped_reason="global_disabled") for d in DOMAINS}
        return _run_due_result(
            path, now_dt, dry_run, details, False, exists, mode=mode,
            propagation_seconds=propagation, leader=_no_leader_meta())
    mode_err = _auto_mode_error(policy)
    if mode_err:
        raise RotationError(mode_err)
    if _is_shared(policy) or _hooks.storage_is_db():
        backend_warn = _shared_backend_warning(policy)
        if backend_warn:
            _warn_once("shared_backend", backend_warn)
        if _is_shared(policy) and propagation <= 0 and not dry_run:
            _warn_once(
                "shared_propagation_zero",
                "security rotation: mode=shared 且 propagation_seconds=0：两阶段传播窗口为 0，"
                "等同原子切换；仅当所有签发/验签方立即读取新配置时使用，否则先增大该值")
        return _run_due_shared(path, cfg, now_dt, dry_run, policy, exists)
    work = copy.deepcopy(cfg)
    _policy, details, changed = _plan_run_due(work, now_dt)
    leader = _no_leader_meta(required=False)
    if not changed or dry_run:
        return _run_due_result(
            path, now_dt, dry_run, details, changed, exists, mode=mode,
            propagation_seconds=propagation, leader=leader)
    with _file_lock(path):
        cfg2, exists2 = _hooks.read_config(path)
        if not exists2:
            raise RotationError(f"security 配置不存在：{path}")
        if cfg2 != cfg:
            policy2 = _ensure_policy_mode_unchanged(
                cfg2, policy, for_auto=True, action="写入")
            propagation = policy2["propagation_seconds"]
            work = copy.deepcopy(cfg2)
            _policy2, details, changed = _plan_run_due(work, now_dt)
            if not changed:
                return _run_due_result(
                    path, now_dt, False, details, False, exists2, mode=mode,
                    propagation_seconds=propagation, leader=leader)
        modified = [d for d in DOMAINS if details[d].get("changed")]
        _validate_write_config(work, modified)
        backup_path, reload_error = _write_config_atomic(path, work)
    return _run_due_result(
        path, now_dt, False, details, True, exists2, applied=True,
        backup_path=backup_path, reload_error=reload_error, mode=mode,
        propagation_seconds=propagation, leader=leader)
