from __future__ import annotations

import errno
import logging
import os
import re
import stat

from src.domains.runtime.agents.file_bytes import decode_content

_log = logging.getLogger(__name__)

SKILLS_DIRNAME = ".skills"

# 来源=五源登记：rationale=标准分块读取步长 64 KiB，与 safe_zip._READ_CHUNK /
# source_fetch._READ_CHUNK_BYTES 同一惯例，流式读取避免一次性载入大文件内存。
READ_CHUNK_BYTES = 64 * 1024

_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


class WorkspacePathError(ValueError):
    pass


def _normalize_input(raw_path: str) -> str:
    raw = str(raw_path or "").strip()
    if not raw:
        raise WorkspacePathError("empty path")
    if "\\" in raw and (_DRIVE_RE.match(raw) or SKILLS_DIRNAME in raw.replace("\\", "/")):
        raw = raw.replace("\\", "/")
    return raw


def _within(root: str, candidate: str) -> bool:
    try:
        return os.path.commonpath([root, candidate]) == root
    except ValueError:
        return False


def _within_real(root: str, candidate: str) -> bool:
    if not _within(root, candidate):
        return False
    try:
        return _within(os.path.realpath(root), os.path.realpath(candidate))
    except OSError as exc:
        _log.warning(f"[workspace_read] realpath check failed for {candidate}: {exc}")
        return False


def normalize_workspace_path(path: str, workspace_root: str = "") -> str:
    raw = _normalize_input(path)
    root = os.path.abspath(workspace_root) if workspace_root else ""
    is_skills_ref = SKILLS_DIRNAME in [part for part in raw.split("/") if part]
    relative_input = False
    if root and not (os.path.isabs(raw) or _DRIVE_RE.match(raw)):
        candidate = os.path.normpath(os.path.join(root, raw))
        relative_input = True
    else:
        candidate = os.path.normpath(raw)
    if root:
        if is_skills_ref:
            skills_root = os.path.normpath(os.path.join(root, SKILLS_DIRNAME))
            if not _within_real(root, skills_root) or not _within_real(skills_root, candidate):
                raise WorkspacePathError(
                    f"path escapes workspace {SKILLS_DIRNAME}: {path}")
        elif relative_input and not _within_real(root, candidate):
            raise WorkspacePathError(f"path escapes workspace: {path}")
        elif not _within_real(root, candidate):
            raise WorkspacePathError(f"path outside workspace: {path}")
    return candidate


def _decode_bytes(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return decode_content(data)


def _read_text_from_fd(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        chunk = os.read(fd, READ_CHUNK_BYTES)
        if not chunk:
            break
        chunks.append(chunk)
    return _decode_bytes(b"".join(chunks))


def _open_anchored(resolved: str, root: str) -> tuple[int, os.stat_result]:
    root_real = os.path.realpath(root)
    resolved_real = os.path.realpath(resolved)
    if not _within(root_real, resolved_real):
        raise WorkspacePathError(f"path outside workspace: {resolved}")
    rel = os.path.relpath(resolved_real, root_real)
    parts = [part for part in rel.split(os.sep) if part not in ("", ".")]
    if not parts:
        raise WorkspacePathError(f"not a regular file: {resolved}")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(root_real, dir_flags)
    try:
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, dir_flags | nofollow, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            fd = os.open(
                parts[-1],
                os.O_RDONLY | getattr(os, "O_BINARY", 0) | nofollow,
                dir_fd=dir_fd,
            )
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise WorkspacePathError(f"symlink or non-directory component: {resolved}") from exc
            raise
        try:
            st = os.fstat(fd)
        except OSError:
            os.close(fd)
            raise
        return fd, st
    finally:
        os.close(dir_fd)


def _open_checked(resolved: str, root: str) -> tuple[int, os.stat_result]:
    if root and os.name == "posix":
        return _open_anchored(resolved, root)
    fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    return fd, st


def read_workspace_file(path: str, *, workspace_root: str = "",
                        read_text=None) -> dict:
    resolved = normalize_workspace_path(path, workspace_root)
    root = os.path.abspath(workspace_root) if workspace_root else ""
    fd, st = _open_checked(resolved, root)
    try:
        if not stat.S_ISREG(st.st_mode):
            raise WorkspacePathError(f"not a regular file: {resolved}")
        file_size = int(st.st_size)
        content = ""
        if read_text is not None:
            try:
                content = read_text(resolved)
            except Exception as exc:
                _log.warning(f"[workspace_read] read failed for {resolved}: {exc}")
        else:
            try:
                content = _read_text_from_fd(fd)
            except OSError as exc:
                _log.warning(f"[workspace_read] read failed for {resolved}: {exc}")
        if not isinstance(content, str):
            content = ""
        if not content and file_size > 0:
            try:
                fallback = _read_text_from_fd(fd)
            except OSError as exc:
                _log.warning(f"[workspace_read] fallback read failed for {resolved}: {exc}")
                fallback = ""
            if fallback:
                _log.warning(
                    f"[workspace_read] empty read for non-empty file "
                    f"({file_size} bytes), recovered from disk: {resolved}")
                content = fallback
            else:
                _log.warning(
                    f"[workspace_read] disk has {file_size} bytes but decoded "
                    f"content is empty: {resolved}")
        return {
            "path": resolved,
            "content": content,
            "total_lines": len(content.splitlines()),
            "file_size": file_size,
        }
    finally:
        os.close(fd)
