"""组织作用域口径（engine/凭据可见性）的单一归一实现。

背景：`org_id` 列跨表为 TEXT，历史行存在 NULL / integer 0 / 字符串 '0' / 'None'
多种“未归属”写法。查询侧 `COALESCE(org_id, 0)` 在 TEXT 列会得到字符串 '0'，
若判定代码写成“str(org_id) 非空即属于别的组织”，平台公共引擎会被全量过滤，
表现为“切到团队组织后引擎/候选列表清空”（本仓 2026-12 实测）。

约定（与 settings._org_key 历史口径一致，Issue #3167）：
- 未归属哨兵族 None/''/0/0.0/False/'0'/'None'（含空白形态）一律归一为 ''；
- 真实归属值归一为去空白字符串（5 / '5' / ' 5 ' -> '5'）。
"""
from __future__ import annotations


def normalize_org_id(value) -> str:
    """把 org_id（裸值或含 org_id 字段的行 dict）归一为可比较字符串。"""
    if isinstance(value, dict):
        value = value.get("org_id")
    if not value:
        return ""
    key = str(value).strip()
    return "" if key in ("0", "None") else key


def engine_visible_for_org(engine, filter_org_id, viewer: str = "") -> bool:
    """引擎是否对当前组织可见：公共引擎（归一后 ''）恒共享，其余按组织相等。

    个人档（scope=user）跟人走：只对属主本人可见（``viewer`` 等于凭据 owner），
    不因为 org_id 相同或为空而暴露给别人。
    """
    scope = str((engine or {}).get("scope") or "").strip().lower()
    if scope == "user":
        owner = str((engine or {}).get("owner_name") or "").strip()
        return bool(owner) and owner == str(viewer or "").strip()
    filter_key = normalize_org_id(filter_org_id)
    if not filter_key:
        return True
    return normalize_org_id(engine) in ("", filter_key)


def filter_engines_by_org(engines, filter_org_id, viewer: str = "") -> list:
    """按统一口径过滤引擎候选（dashboard 弹窗与场景复制共用）。"""
    return [e for e in (engines or []) if engine_visible_for_org(e, filter_org_id, viewer)]
