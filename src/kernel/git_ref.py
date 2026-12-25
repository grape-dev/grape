
from __future__ import annotations

import re

__all__ = [
    "MAX_BRANCH_NAME_LENGTH",
    "is_commit_sha",
    "is_valid_branch_name",
    "validate_branch_name",
    "validate_source_ref",
]

MAX_BRANCH_NAME_LENGTH = 255

_FULL_REF_PREFIXES = ("refs/heads/", "refs/remotes/")

_EXTRA_FORBIDDEN_CHARS = ("'", '"')

_HINT_CHARSET = "仅支持字母、数字、'-'、'_'、'/'、'.'"

_SHA_RE = re.compile(r"(?i)[0-9a-f]{4,40}")


def validate_branch_name(name) -> str:
    text = str(name if name is not None else "").strip()
    if not text:
        return "分支名不能为空"
    if len(text) > MAX_BRANCH_NAME_LENGTH:
        return (f"分支名长度不能超过 {MAX_BRANCH_NAME_LENGTH} 个字符"
                f"（当前 {len(text)}）")

    if text == "@":
        return "分支名不能是单个 '@'"
    for prefix in _FULL_REF_PREFIXES:
        if text.startswith(prefix):
            return (f"分支名不应包含 '{prefix}' 前缀，请直接填写分支名"
                    f"（如 feat/my-branch）")

    if text.startswith("-"):
        return "分支名不能以 '-' 开头"
    if text.startswith("/"):
        return "分支名不能以 '/' 开头"
    if text.startswith("."):
        return "分支名不能以 '.' 开头"
    if text.endswith("/"):
        return "分支名不能以 '/' 结尾"
    if text.endswith("."):
        return "分支名不能以 '.' 结尾"
    if text.endswith(".lock"):
        return "分支名不能以 '.lock' 结尾"

    if ".." in text:
        return "分支名不能包含连续的 '..'"
    if "@{" in text:
        return "分支名不能包含 '@{'"
    if "//" in text:
        return "分支名不能包含连续的 '//'"

    for segment in text.split("/"):
        if segment.startswith("."):
            return "分支名的每一级不能以 '.' 开头"

    for char in text:
        if ord(char) < 0x20 or ord(char) == 0x7F:
            return "分支名不能包含控制字符"
    if " " in text:
        return f"分支名不能包含空格，{_HINT_CHARSET}"
    for char in ("~", "^", ":", "?", "*", "[", "\\") + _EXTRA_FORBIDDEN_CHARS:
        if char in text:
            return f"分支名不能包含字符 '{char}'，{_HINT_CHARSET}"
    return ""


def is_valid_branch_name(name) -> bool:
    return not validate_branch_name(name)


def is_commit_sha(ref) -> bool:
    return bool(_SHA_RE.fullmatch(str(ref if ref is not None else "").strip()))


def validate_source_ref(ref) -> str:
    text = str(ref if ref is not None else "").strip()
    if is_commit_sha(text):
        return ""
    return validate_branch_name(text)
