"""AI 填写：自定义变量字段的规整（名称大写、去重、非法名剔除）。"""
from __future__ import annotations

from src.domains.mgmt.routes.skills import _normalize_ai_meta


def test_custom_vars_uppercased_and_deduped():
    raw = (
        '{"summary": "s", "custom_vars": ['
        '{"name": "huawei_ak", "desc": "华为云 AK", "example": "20 位"},'
        '{"name": "HUAWEI_AK", "desc": "重复项"},'
        '{"name": "bad name", "desc": "非法"},'
        '{"name": "VODTOKEN"}]}'
    )
    meta = _normalize_ai_meta(raw)
    assert meta["custom_vars"] == [
        {"name": "HUAWEI_AK", "desc": "华为云 AK", "example": "20 位"},
        {"name": "VODTOKEN", "desc": ""},
    ]


def test_custom_vars_only_payload_is_valid():
    meta = _normalize_ai_meta('{"custom_vars": [{"name": "GITCODE_PATH", "desc": "token"}]}')
    assert meta["custom_vars"] == [{"name": "GITCODE_PATH", "desc": "token"}]