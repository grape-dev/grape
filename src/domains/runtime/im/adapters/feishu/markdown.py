from __future__ import annotations

from src.domains.runtime.im.lark_md import to_lark_md as _to_lark


def render_markdown(text: str) -> str:
    return _to_lark(text)


__all__ = ["render_markdown"]
