from __future__ import annotations

import re

MAX_SEGMENT_CHARS = 100
MAX_PATH_CHARS = 255
_FORBIDDEN_CHARS = frozenset('\\:*?"<>|\x00')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class RepoPathError(ValueError):
    pass


def validate_repo_path(path: str, *, min_segments: int = 2) -> str:
    raw = str(path or "").strip()
    if not raw:
        raise RepoPathError("仓库路径为空")
    if len(raw) > MAX_PATH_CHARS:
        raise RepoPathError(f"仓库路径过长（>{MAX_PATH_CHARS}）")
    normalized = raw.strip("/")
    if not normalized:
        raise RepoPathError("仓库路径只有分隔符")
    if "//" in normalized:
        raise RepoPathError("仓库路径含空段")
    if _CONTROL_RE.search(normalized):
        raise RepoPathError("仓库路径含控制字符")
    segments = normalized.split("/")
    if len(segments) < min_segments:
        raise RepoPathError(f"仓库路径至少需要 {min_segments} 段")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise RepoPathError(f"仓库路径含非法段: {seg!r}")
        if seg != seg.strip():
            raise RepoPathError(f"仓库路径段含首尾空白: {seg!r}")
        if any(ch.isspace() for ch in seg):
            raise RepoPathError(f"仓库路径段含空白: {seg!r}")
        if len(seg) > MAX_SEGMENT_CHARS:
            raise RepoPathError(f"仓库路径段过长（>{MAX_SEGMENT_CHARS}）")
        if _FORBIDDEN_CHARS & set(seg):
            raise RepoPathError(f"仓库路径段含非法字符: {seg!r}")
    return normalized


def is_valid_repo_path(path: str, *, min_segments: int = 2) -> bool:
    try:
        validate_repo_path(path, min_segments=min_segments)
    except RepoPathError:
        return False
    return True
