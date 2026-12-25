from __future__ import annotations

import os
import tempfile
from typing import Optional

from src.kernel.config import WORKSPACE_DIR


def write_text(path: str, content: str, encoding: str = "utf-8") -> None:
    _dir = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(_dir, exist_ok=True)
    _fd, _tmp = tempfile.mkstemp(dir=_dir, suffix=".tmp", prefix=".atomic_")
    try:
        with os.fdopen(_fd, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(_tmp, path)
        _dir_fd = os.open(_dir, os.O_RDONLY)
        try:
            os.fsync(_dir_fd)
        except OSError:
            pass
        finally:
            os.close(_dir_fd)
    except Exception:
        try:
            os.unlink(_tmp)
        except FileNotFoundError:
            pass
        raise


def write_bytes(path: str, data: bytes) -> None:
    _dir = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(_dir, exist_ok=True)
    _fd, _tmp = tempfile.mkstemp(dir=_dir, suffix=".tmp", prefix=".atomic_")
    try:
        with os.fdopen(_fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(_tmp, path)
        _dir_fd = os.open(_dir, os.O_RDONLY)
        try:
            os.fsync(_dir_fd)
        except OSError:
            pass
        finally:
            os.close(_dir_fd)
    except Exception:
        try:
            os.unlink(_tmp)
        except FileNotFoundError:
            pass
        raise


def read_text(path: str, encoding: str = "utf-8") -> str | None:
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding=encoding) as f:
        return f.read()


def read_bytes(path: str) -> bytes | None:
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return f.read()


def append_text(path: str, content: str, encoding: str = "utf-8") -> None:
    _dir = os.path.dirname(path)
    os.makedirs(_dir, exist_ok=True)
    with open(path, "a", encoding=encoding) as f:
        f.write(content)


def safe_join(repo_key: str, *rel_parts: str) -> str:
    from src.kernel.repo_key import workspace_repo_dir
    base = workspace_repo_dir(repo_key)
    full = os.path.normpath(os.path.join(base, *rel_parts))
    if full != base and not full.startswith(base + os.sep):
        raise ValueError(f"path traversal detected: {full} outside {base}")
    return full


def safe_workspace_path(file_path: str) -> str:
    full = os.path.normpath(os.path.join(WORKSPACE_DIR, file_path))
    if full != WORKSPACE_DIR and not full.startswith(WORKSPACE_DIR + os.sep):
        raise ValueError(f"path traversal detected: {full} outside {WORKSPACE_DIR}")
    return full
