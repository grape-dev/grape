"""security_rotation.storage — split module (facade: src.kernel.security_rotation)."""
from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
import threading
from contextlib import contextmanager

from src.kernel import security_config as _sc
from src.kernel import security_rotation_metrics as _metrics
from .contract import RotationError, _BACKUP_SUFFIX, _LOCK_REGISTRY, _LOCK_REGISTRY_GUARD, _LOCK_SUFFIX, _PROCESS_LOCK_WARNED, log
from . import hooks as _hooks


def _get_process_lock(lock_path: str) -> threading.Lock:
    with _LOCK_REGISTRY_GUARD:
        lock = _LOCK_REGISTRY.get(lock_path)
        if lock is None:
            lock = threading.Lock()
            _LOCK_REGISTRY[lock_path] = lock
        return lock


@contextmanager
def _file_lock(config_path: str):
    """同配置路径的互斥写锁：POSIX fcntl.flock 失败即 fail-closed；Windows 仅进程内锁。

    DB 密钥环模式由 DB leader 锁串行（不在配置目录写 .rotation.lock，也不要求
    本地存在 security.json 所在可写目录），这里直接放行。
    """
    if _hooks.storage_is_db():
        yield
        return
    lock_path = config_path + _LOCK_SUFFIX
    local_lock = _get_process_lock(lock_path)
    with local_lock:
        _fcntl = _hooks.fcntl_module()
        if _fcntl is None:
            with _LOCK_REGISTRY_GUARD:
                first = lock_path not in _PROCESS_LOCK_WARNED
                if first:
                    _PROCESS_LOCK_WARNED.add(lock_path)
            if first:
                log.warning(
                    "security rotation: fcntl unavailable (Windows); 仅使用进程内锁，"
                    f"跨进程互斥不可用：{lock_path}")
            yield
            return
        fd = None
        try:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            except OSError as e:
                log.error(f"security rotation: 无法打开轮换文件锁 {lock_path}: {e}")
                raise RotationError(
                    f"无法获取轮换文件锁（打开锁文件失败，拒绝无锁写入）：{lock_path}: {e}") from e
            try:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            except (OSError, AttributeError) as e:
                log.error(f"security rotation: 无法获取轮换文件锁 {lock_path}: {e}")
                raise RotationError(
                    f"无法获取轮换文件锁（flock 失败，拒绝无锁写入）：{lock_path}: {e}") from e
            yield
        finally:
            if fd is not None:
                try:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
                except (OSError, AttributeError) as e:
                    log.warning(f"security rotation: 释放轮换文件锁失败 {lock_path}: {e}")
                try:
                    os.close(fd)
                except OSError:
                    pass


def _fsync_dir(directory: str) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _existing_owner(path: str) -> tuple[int, int] | None:
    """目标文件当前 uid/gid；不存在返回 None，其它 stat 失败视为错误。"""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise RotationError(f"读取目标文件属主失败：{path}: {e}") from e
    return int(st.st_uid), int(st.st_gid)


def _apply_temp_owner(tmp_path: str, owner: tuple[int, int] | None,
                      target_label: str) -> None:
    """把临时文件 chown 到目标原属主；无法保留时 fail-closed（不支持 chown 的平台跳过）。"""
    if owner is None:
        return
    if os.name == "nt" or not hasattr(os, "chown"):
        return
    try:
        os.chown(tmp_path, owner[0], owner[1])
    except (AttributeError, NotImplementedError) as e:
        log.warning(
            f"security rotation: 当前平台不支持 chown，跳过属主保留（{target_label}）: {e}")
        return
    except OSError as e:
        if getattr(e, "errno", None) in (
                errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
            log.warning(
                f"security rotation: 文件系统不支持 chown，跳过属主保留（{target_label}）: {e}")
            return
        raise RotationError(
            f"无法保留 {target_label} 的原属主（uid={owner[0]} gid={owner[1]}）；"
            f"为避免静默改变属主，拒绝替换：{e}") from e


def _atomic_write_bytes(path: str, data: bytes, mode: int) -> None:
    owner = _hooks.existing_owner(path)
    directory = os.path.dirname(path) or "."
    base = os.path.basename(path)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{base}.tmp-", dir=directory)
    keep_fd = fd
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "wb") as f:
            keep_fd = -1
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _apply_temp_owner(tmp_path, owner, path)
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
        _fsync_dir(directory)
    except Exception:
        if keep_fd >= 0:
            try:
                os.close(keep_fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _reload_runtime() -> str:
    """写后热加载；reload 失败不撤销已落盘配置，返回错误文本供结果/日志。"""
    try:
        _sc.reload()
        return ""
    except Exception as e:  # noqa: BLE001 - reload 失败不掩盖已成功写入
        log.warning(f"security rotation: security_config.reload() failed: {e}")
        return f"{type(e).__name__}: {e}"


def _write_config_atomic(path: str, new_cfg: dict) -> tuple[str | None, str]:
    """写权威配置：DB 密钥环模式经契约加密写 mgmt 密钥环表；文件模式备份 + 原子替换 + reload。

    失败抛 RotationError 且不覆盖原配置。
    """
    if _hooks.storage_is_db():
        try:
            _sc.write_db_security_config(new_cfg)
            _metrics.record_keyring_write("rotation")
            return None, ""
        except Exception as e:  # noqa: BLE001
            raise RotationError(f"写入 security_keyring DB 失败：{e}") from e
    try:
        with open(path, "rb") as f:
            old_bytes = f.read()
    except OSError as e:
        raise RotationError(f"读取 security 配置失败：{path}: {e}") from e
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode) & 0o777
    except OSError:
        mode = 0o600
    if not mode:
        mode = 0o600
    try:
        text = json.dumps(new_cfg, ensure_ascii=False, indent=2) + "\n"
        reparsed = json.loads(text)
    except Exception as e:
        raise RotationError(f"待写入 security 配置无法序列化：{e}") from e
    if not isinstance(reparsed, dict):
        raise RotationError("待写入 security 配置根必须是 JSON 对象")
    backup_path = path + _BACKUP_SUFFIX
    try:
        _atomic_write_bytes(backup_path, old_bytes, 0o600)
    except Exception as e:
        raise RotationError(f"写备份失败，已取消轮换写入：{backup_path}: {e}") from e
    try:
        _atomic_write_bytes(path, text.encode("utf-8"), mode)
    except Exception as e:
        raise RotationError(f"写入 security 配置失败（原文件未变）：{path}: {e}") from e
    reload_error = _hooks.reload_runtime()
    _metrics.record_keyring_write("rotation")
    return backup_path, reload_error
