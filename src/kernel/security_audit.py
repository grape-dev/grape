"""安全轮换/密钥环写入的审计桥（kernel → mgmt audit，不反向依赖 domain）。

kernel 模块不能 import domain；由 mgmt 的 audit 模块在加载时注册 writer，
或 CLI 入口显式注册。未注册时只降级 debug 日志（绝不因审计故障阻断安全操作）。
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_WRITER = None

# 密钥环写/DDL 本地运维能力标记：只允许单进程入口/运维 CLI 显式开启，
# 不默认放行未识别域的进程。
# 授权必须同时满足「进程内能力已开启」+「环境变量标记」：仅继承环境变量的
# 子进程/ fork 不满足进程内能力（fork 后由 at_fork 钩子清空），因此不能靠
# 派生子进程隐式获得写/DDL 权限；environment 剥离仍是额外卫生措施。
KEYRING_LOCAL_ADMIN_ENV = "GRAPE_KEYRING_LOCAL_ADMIN"
KEYRING_LOCAL_ADMIN_VALUE = "1"
_LOCAL_ADMIN_ACTIVE = False


def set_local_admin_process(enabled: bool = True) -> None:
    """在当前进程内开启/关闭本地运维能力（不跨 fork/exec 继承）。"""
    global _LOCAL_ADMIN_ACTIVE
    _LOCAL_ADMIN_ACTIVE = bool(enabled)


def keyring_local_admin_enabled() -> bool:
    return (_LOCAL_ADMIN_ACTIVE
            and os.environ.get(KEYRING_LOCAL_ADMIN_ENV) == KEYRING_LOCAL_ADMIN_VALUE)


@contextlib.contextmanager
def local_admin_context():
    """只在当前 with 代码块内开启本地运维能力；退出恢复原值。"""
    prev_env = os.environ.get(KEYRING_LOCAL_ADMIN_ENV)
    prev_active = _LOCAL_ADMIN_ACTIVE
    os.environ[KEYRING_LOCAL_ADMIN_ENV] = KEYRING_LOCAL_ADMIN_VALUE
    set_local_admin_process(True)
    try:
        yield
    finally:
        if prev_env is None:
            os.environ.pop(KEYRING_LOCAL_ADMIN_ENV, None)
        else:
            os.environ[KEYRING_LOCAL_ADMIN_ENV] = prev_env
        set_local_admin_process(prev_active)


def _clear_local_admin_after_fork() -> None:
    """fork 子进程不得继承本地运维能力（exec 子进程本身不会继承进程内标志）。"""
    global _LOCAL_ADMIN_ACTIVE
    _LOCAL_ADMIN_ACTIVE = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_clear_local_admin_after_fork)


def strip_keyring_local_admin_env(env=None) -> dict:
    """复制环境并剥离本地运维标记，用于派生子进程前阻断能力隐式继承。"""
    out = dict(os.environ if env is None else env)
    out.pop(KEYRING_LOCAL_ADMIN_ENV, None)
    return out


def register_writer(writer) -> None:
    global _WRITER
    with _LOCK:
        _WRITER = writer


def clear_writer_for_tests() -> None:
    global _WRITER
    with _LOCK:
        _WRITER = None


def emit(event_type: str, detail: dict | None = None, *,
         operator_id="0", user_id="0") -> None:
    """写一条审计事件；writer 缺失/失败只记录 debug/warning，不抛异常。"""
    with _LOCK:
        writer = _WRITER
    if writer is None:
        log.debug(f"security audit writer not registered, skip {event_type}")
        return
    try:
        writer(event_type, operator_id=operator_id, user_id=user_id,
               detail=dict(detail or {}))
    except Exception as e:  # noqa: BLE001
        log.warning(f"security audit emit failed ({event_type}): {e}")
