import re

REPO_NAME_MAX_LENGTH = 100
REPO_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_repo_name(name: str, label: str = "仓库名称") -> tuple[bool, str]:
    _name = (name or "").strip()
    if not _name:
        return False, f"{label}不能为空"
    if len(_name) > REPO_NAME_MAX_LENGTH:
        return False, f"{label}不能超过 {REPO_NAME_MAX_LENGTH} 个字符"
    if not REPO_NAME_PATTERN.match(_name):
        return False, f"{label}只能包含字母、数字、下划线、连字符和点"
    if _name in (".", ".."):
        return False, f"{label}不能为 . 或 .."
    return True, ""
