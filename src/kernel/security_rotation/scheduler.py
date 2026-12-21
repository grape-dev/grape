"""security_rotation.scheduler — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import os
import threading

from .contract import DOMAINS, _DEFAULT_CHECK_MINUTES, _DEFAULT_STOP_TIMEOUT_SECONDS, _SCHEDULER_ENV, _SCHEDULER_MIN_SLEEP, _SECONDS_PER_MINUTE, log
from .policy import _auto_mode_error, _parse_rotation_policy, _resolve_config_path, _shared_backend_warning, _warn_once
from . import hooks as _hooks


_scheduler_lock = threading.Lock()


_scheduler_thread: threading.Thread | None = None


_scheduler_stop_event: threading.Event | None = None


def _scheduler_interval_seconds(config_path, fixed_interval) -> float:
    if fixed_interval is not None:
        try:
            value = float(fixed_interval)
            if value > 0:
                return max(_SCHEDULER_MIN_SLEEP, value)
        except (TypeError, ValueError):
            pass
    env_raw = (os.environ.get(_SCHEDULER_ENV, "") or "").strip()
    if env_raw:
        try:
            value = float(env_raw)
            if value > 0:
                return max(_SCHEDULER_MIN_SLEEP, value)
        except ValueError:
            pass
    try:
        cfg, _exists = _hooks.read_config(_resolve_config_path(config_path))
        policy = _parse_rotation_policy(cfg)
        return max(
            _SCHEDULER_MIN_SLEEP,
            policy["check_interval_minutes"] * _SECONDS_PER_MINUTE)
    except Exception:
        return max(
            _SCHEDULER_MIN_SLEEP,
            _DEFAULT_CHECK_MINUTES * _SECONDS_PER_MINUTE)


def _scheduler_cycle(config_path) -> None:
    """单轮：仅当全局+某域 enabled 且该域有 config 池时调用 run_due_rotations。"""
    path = _resolve_config_path(config_path)
    try:
        cfg, exists = _hooks.read_config(path)
        if not exists:
            return
        policy = _parse_rotation_policy(cfg)
    except Exception as e:  # noqa: BLE001 - 调度线程不得因配置错误退出
        log.warning(f"security rotation scheduler: config check skipped: {e}")
        return
    if not policy["enabled"]:
        return
    for warning in policy.get("warnings") or []:
        log.warning(f"security rotation scheduler: {warning}")
    mode_err = _auto_mode_error(policy)
    if mode_err:
        log.warning(
            f"security rotation scheduler: {mode_err}；自动轮换跳过，不写配置")
        return
    backend_warn = _shared_backend_warning(policy)
    if backend_warn:
        _warn_once("shared_backend", backend_warn)
    should_run = False
    for domain in DOMAINS:
        if not policy["domains"][domain]["enabled"]:
            continue
        block = cfg.get(domain)
        if block is None:
            continue
        if not isinstance(block, dict):
            should_run = True  # 让 run_due 记录/暴露配置错误
            continue
        raw = block.get("secret_keys")
        if isinstance(raw, str) and raw.strip():
            should_run = True
        elif raw is not None and not isinstance(raw, str):
            should_run = True
    if not should_run:
        return
    try:
        if config_path is None:
            result = _hooks.run_due_rotations(trigger="scheduler")
        else:
            result = _hooks.run_due_rotations(config_path=path, trigger="scheduler")
        if isinstance(result, dict):
            leader = result.get("leader") or {}
            if leader.get("required") and not leader.get("acquired"):
                log.warning(
                    "security rotation scheduler: leader lock unavailable; "
                    "本轮跳过，不写配置")
            pending = result.get("pending") or {}
            if pending:
                log.info(
                    "security rotation scheduler: pending stage waiting propagation: "
                    + ",".join(sorted(pending)))
    except Exception as e:  # noqa: BLE001 - 单轮失败只告警，下一轮重试
        log.warning(f"security rotation scheduler: run_due_rotations failed: {e}")


def _scheduler_loop(stop_event: threading.Event, config_path, fixed_interval) -> None:
    while not stop_event.is_set():
        try:
            _scheduler_cycle(config_path)
        except Exception as e:  # noqa: BLE001 - 线程兜底，不因单轮异常退出
            log.warning(f"security rotation scheduler cycle failed: {e}")
        interval = _scheduler_interval_seconds(config_path, fixed_interval)
        if stop_event.wait(interval):
            return


def start_rotation_scheduler(config_path=None, interval_seconds=None) -> bool:
    """幂等启动后台轮换线程；返回 True=本次新启动，False=已在运行。"""
    global _scheduler_thread, _scheduler_stop_event
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return False
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_scheduler_loop,
            args=(stop_event, config_path, interval_seconds),
            name="security-key-rotation",
            daemon=True,
        )
        _scheduler_stop_event = stop_event
        _scheduler_thread = thread
        thread.start()
        return True


def stop_rotation_scheduler(
        timeout: float = _DEFAULT_STOP_TIMEOUT_SECONDS) -> bool:
    """幂等停止后台轮换线程；返回 True=本次确实停止了运行中的线程。"""
    global _scheduler_thread, _scheduler_stop_event
    with _scheduler_lock:
        thread = _scheduler_thread
        stop_event = _scheduler_stop_event
        _scheduler_thread = None
        _scheduler_stop_event = None
    if stop_event is not None:
        stop_event.set()
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=timeout)
    return bool(thread is not None and not thread.is_alive())
