# -*- coding: utf-8 -*-
"""Issue #5999：场景节点 Soul —— 保存校验与展示口径。

覆盖：
- SceneNodeInput 放行 soul / soul_name（nodes 原样落 nodes_json，不动表结构）；
- 三个不变式：skill 或 soul 至少其一；soul ≤20000 字符；空白 soul 视为未配置；
- soul-only 节点在 scene_targets 判定为 resolvable（不报红点）；
- 场景技能解析仅取 skill，不把 soul 当技能。
"""
import os
import sys

import pytest
from fastapi import HTTPException

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)


def _validate(nodes, **kw):
    from src.domains.mgmt.routes.scenes import _validate_scene_nodes
    return _validate_scene_nodes(nodes, **kw)


def test_scene_node_input_accepts_soul_fields():
    from src.domains.mgmt.routes.scenes import SceneNodeInput
    node = SceneNodeInput(id="coding", tag="coding", soul="你是搭档\n写代码 🚀",
                          soul_name="我的编码伙伴")
    dumped = node.model_dump()
    assert dumped["soul"] == "你是搭档\n写代码 🚀"
    assert dumped["soul_name"] == "我的编码伙伴"
    assert dumped["skill"] == ""


def test_soul_only_and_skill_only_pass():
    _validate([{"id": "coding", "tag": "coding", "skill": "", "soul": "人格正文"}])
    _validate([{"id": "qa", "tag": "qa", "skill": "qa-cli", "soul": ""}])


def test_double_empty_rejected_with_node_tag():
    with pytest.raises(HTTPException) as ei:
        _validate([{"id": "coding", "tag": "编码", "skill": "", "soul": "  \n\t "}])
    assert ei.value.status_code == 400
    assert "编码" in ei.value.detail["message"]
    assert "未配置技能或 Soul" in ei.value.detail["message"]


def test_blank_soul_equals_unconfigured():
    with pytest.raises(HTTPException):
        _validate([{"id": "qa", "tag": "qa", "skill": "", "soul": "\n   "}])


def test_soul_over_limit_rejected_with_counts():
    from src.domains.mgmt.routes.scenes import SOUL_MAX_LEN
    with pytest.raises(HTTPException) as ei:
        _validate([{"id": "coding", "tag": "coding", "soul": "x" * (SOUL_MAX_LEN + 1)}])
    msg = ei.value.detail["message"]
    assert str(SOUL_MAX_LEN + 1) in msg and str(SOUL_MAX_LEN) in msg


def test_at_limit_accepted():
    from src.domains.mgmt.routes.scenes import SOUL_MAX_LEN
    _validate([{"id": "coding", "tag": "coding", "soul": "x" * SOUL_MAX_LEN}])


def test_disabled_node_skips_presence_check():
    _validate([{"id": "sre", "tag": "sre", "skill": "", "soul": "", "enabled": False}])


def test_copy_mode_allows_empty_configuration_but_checks_length():
    _validate([{"id": "qa", "tag": "qa", "skill": "", "soul": ""}],
              require_configured=False)
    with pytest.raises(HTTPException):
        _validate([{"id": "qa", "tag": "qa", "soul": "x" * 20001}],
                  require_configured=False)


def test_soul_only_scope_check_is_resolvable():
    from src.api.scene_targets import _node_scope_check
    out = _node_scope_check({"id": "qa", "tag": "qa", "skill": "",
                             "soul": "persistent reviewer"}, "gitcode:o/r")
    assert out["resolvable"] is True
    assert out["scope_check"]["ok"] is True
    assert out["scope_check"]["reason"] == "节点使用自定义 Soul，无技能绑定"
    assert out["scope_check"]["skill"] == ""


def test_parse_scene_skills_ignores_soul_only_nodes():
    from src.domains.mgmt.routes.scenes import _parse_scene_skills
    import json
    nodes = [{"id": "coding", "skill": "", "soul": "x"},
             {"id": "qa", "skill": "qa-cli"}]
    assert _parse_scene_skills(json.dumps(nodes)) == ["qa-cli"]


def test_scene_precheck_treats_soul_only_as_configured():
    from src.domains.runtime.scene_precheck import _check_skill
    problems = []
    _check_skill({"id": "qa", "tag": "qa", "skill": "", "soul": "review persona"},
                 "qa", "gitcode:o/r", {}, problems)
    assert problems == [], "soul-only 节点应视为已配置，不报缺少技能"


def test_skill_pending_node_exempt_from_presence_check():
    """Issue #1844 × #5999：复制剥离个人技能后的 skill_pending 待重选节点，
    skill 为空是合法中间态——保存不得被 400 卡死。"""
    _validate([{"id": "coding", "tag": "coding", "skill": "",
                "skill_pending": "theirs-user-skill"}])
