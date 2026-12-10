from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

__all__ = [
    "row_to_card_raw",
    "SEMANTIC_EMPTY_KEYS",
    "JSON_CARD_KEYS",
    "decode_card_value",
]

JSON_CARD_KEYS = frozenset({
    "webhook_action_map",
    "webhook_body_paths",
    "webhook_content_key_paths",
    "webhook_redact_keys",
    "webhook_object_family_paths",
})


def decode_card_value(key: str, value: Any) -> Any:
    if key not in JSON_CARD_KEYS or not isinstance(value, str) or not value.strip():
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value

#: 表行里不属于「卡定义」的列（主键/来源/时间戳/启用开关等）
_NON_CARD_COLUMNS = frozenset({"id", "provider", "source", "config_hash", "created_at", "updated_at", "enabled"})

#: **空串有语义**的列：显式 "" = 该平台没有 managed_repos 物理列（S128/D106 终态，
#: 凭据只落 grape_t_repo_credentials 单表），与「键缺席 = 未声明 → 派生列名」必须
#: 区分。其余列的空串一律按「未配置」省略（可选枚举列不能被 "" 判成非法值）。
#:
#: 这张表是**单一事实点**：契约通道（`card_contract`）与表通道都引用它，避免同一
#: 语义两处实现漂移（S128 终态曾被契约/投影两侧各自丢弃空串 → gitee/gitlab 退役
#: 列在每次冷启动被重新派生建出）。
SEMANTIC_EMPTY_KEYS = frozenset({"token_storage_field", "webhook_token_field"})


def row_to_card_raw(
    row: Mapping[str, Any],
    columns: Iterable[str],
    skip: Iterable[str] = (),
) -> dict:
    skipped = _NON_CARD_COLUMNS | frozenset(skip)
    out: dict[str, Any] = {}
    for col in columns:
        if col in skipped:
            continue
        value = row.get(col)
        if value is None:
            continue
        if value == "" and col not in SEMANTIC_EMPTY_KEYS:
            continue
        out[col] = decode_card_value(col, value)
    return out
