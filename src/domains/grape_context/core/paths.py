from __future__ import annotations

from pathlib import PurePosixPath

from src.domains.grape_context.domain.errors import ValidationError


def safe_path(path: str) -> str:
    raw = str(path or "")
    if not raw or "\x00" in raw:
        raise ValidationError("empty context path")
    text = raw.replace("\\", "/")
    if text.startswith("/") or (len(text) > 1 and text[1] == ":" and text[0].isalpha()):
        raise ValidationError(f"unsafe context path: {path!r}")
    if any(part in ("", ".", "..") for part in text.split("/")):
        raise ValidationError(f"unsafe context path: {path!r}")
    pure = PurePosixPath(text)
    if pure.is_absolute():
        raise ValidationError(f"unsafe context path: {path!r}")
    return str(pure)


def namespace_path(namespace: str, *parts: str) -> str:
    segments = [str(namespace or "").strip("/")] + [str(p).strip("/") for p in parts if str(p)]
    return safe_path("/".join(segments))
