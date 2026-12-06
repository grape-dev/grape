"""skill.custom_vars：校验、详情回传与迁移幂等。"""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi import HTTPException

import src.domains.runtime.migrations.skill_detail_tables as mig
import src.domains.mgmt.routes.skills as skills_mod


def _bad(raw, needle):
    with pytest.raises(HTTPException) as ei:
        skills_mod._clean_custom_vars(raw)
    assert ei.value.status_code == 400 and needle in ei.value.detail["message"]


def test_clean_custom_vars_normalizes_and_keeps_english():
    out = skills_mod._clean_custom_vars([
        {"name": "huawei_ak", "desc": "华为云 AK", "example": "20 位", "desc_en": "Huawei Cloud AK"},
        {"name": "BLOG_HOST", "desc": "博客地址"},
    ])
    assert out == [
        {"name": "HUAWEI_AK", "desc": "华为云 AK", "example": "20 位", "desc_en": "Huawei Cloud AK"},
        {"name": "BLOG_HOST", "desc": "博客地址"},
    ]


def test_clean_custom_vars_rejects_invalid_shapes():
    _bad("not-a-list", "数组")
    _bad([1], "对象")
    _bad([{"name": "bad name"}], "不合法")
    _bad([{"name": "A"}], "不合法")            # 至少 2 个字符
    _bad([{"name": "A_B"}, {"name": "A_B"}], "重复")
    _bad([{"name": "OK_VAR", "desc": "x" * (skills_mod._CUSTOM_VAR_DESC_MAX + 1)}], "说明")


def test_clean_custom_vars_truncates_example():
    out = skills_mod._clean_custom_vars([
        {"name": "ECS_IP", "desc": "ip", "example": "x" * 500},
    ])
    assert len(out[0]["example"]) == skills_mod._CUSTOM_VAR_EXAMPLE_MAX


def test_clean_custom_vars_caps_items():
    raw = [{"name": f"V_{i:03d}", "desc": "d"} for i in range(skills_mod._CUSTOM_VARS_MAX + 10)]
    assert len(skills_mod._clean_custom_vars(raw)) == skills_mod._CUSTOM_VARS_MAX


def test_migration_adds_column_idempotently(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE skill (id INTEGER PRIMARY KEY, skill_name TEXT)")
    monkeypatch.setattr("src.kernel.session_manager.db", conn)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", __import__("threading").RLock())
    mig.add_skill_custom_vars()
    mig.add_skill_custom_vars()
    cols = [r[1] for r in conn.execute("pragma table_info(skill)")]
    assert "custom_vars" in cols