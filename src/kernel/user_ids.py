
from typing import Any

__all__ = ["USER_ID_UNSET", "has_user_id", "norm_uid", "user_id_set_sql", "user_id_unset_sql"]

USER_ID_UNSET = frozenset({"", "0", "none", "null"})


def has_user_id(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() not in USER_ID_UNSET


def norm_uid(value: Any) -> int | str:
    text = str(value if value is not None else "").strip()
    try:
        return int(text)
    except (TypeError, ValueError):
        return text


def user_id_set_sql(col: str = "user_id") -> str:
    return f"{col} IS NOT NULL AND {col} NOT IN ('', '0')"


def user_id_unset_sql(col: str = "user_id") -> str:
    return f"({col} IS NULL OR {col} IN ('', '0'))"
