import os
import subprocess

import pytest

JS_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "src", "api", "frontend", "app", "src", "views", "DashboardView.vue"
)


@pytest.fixture(scope="module")
def js_content():
    with open(JS_PATH, "r", encoding="utf-8") as f:
        return f.read()


def _extract_function_section(src, marker):
    start = src.find(marker)
    assert start >= 0, f"未找到 {marker}"
    return start


class TestSelectAgentSkillWritesDisplayName:

    def test_select_writes_skill_display_name_from_cache(self, js_content):
        matches = js_content.count(
            "node.skill_display_name = skillName ? ((entry && entry.display) || skillName) : ''"
        )
        assert matches == 2, (
            f"selectAgentSkill 应有两处实现均写 node.skill_display_name，实际 {matches}"
        )

    def test_select_sets_skill_to_skillName_or_empty(self, js_content):
        assert js_content.count("node.skill = skillName || '';") == 2, (
            "两处 selectAgentSkill 应将 node.skill 设为 skillName || ''"
        )

    def test_select_uses_skill_pick_cache(self, js_content):
        assert js_content.count("var cache = (window._skillPickCache || {})[agentType] || {};") == 2, (
            "两处 selectAgentSkill 应从 window._skillPickCache 取 cache"
        )

    def test_select_returns_safely_when_node_missing(self, js_content):
        select_sections = []
        for marker in ["window.selectAgentSkill = function(agentType, skillName, skillKey)"]:
            start = js_content.find(marker)
            assert start >= 0, "selectAgentSkill 函数未找到"
            section = js_content[start:start + 400]
            select_sections.append(section)
        for i, sec in enumerate(select_sections):
            assert "if (!node) return;" in sec, f"第 {i + 1} 处 selectAgentSkill 缺少 node 守卫"


class TestToggleAgentInSceneClearsDisplayName:

    def test_disable_clears_skill_display_name(self, js_content):
        matches = js_content.count(
            "node.skill = ''; node.skill_display_name = ''; node.engine_runtime_ids = [];"
        )
        assert matches == 2, (
            f"两处 toggleAgentInScene 禁用分支应清 skill_display_name，实际 {matches}"
        )


class TestRenderSceneEditModeInheritsDisplayName:

    def test_editnodes_inherit_skill_display_name(self, js_content):
        assert (
            "skill_display_name: node.skill_display_name || ag.skill_display_name || ''"
            in js_content
        ), "_renderSceneEditMode editNodes 构建应继承 skill_display_name"

    def test_editnodes_disabled_branch_has_empty_skill_display_name(self, js_content):
        assert "skill: '', skill_display_name: '', mode: 'emit'" in js_content, (
            "editNodes 置灰分支应含 skill_display_name: ''"
        )


class TestCreateModeEditNodesInit:

    def test_create_mode_editnodes_init_has_skill_display_name(self, js_content):
        assert "skill: '', skill_display_name: '', mode: 'emit'" in js_content, (
            "创建模式初始 editNodes 应含 skill_display_name: ''"
        )


class TestRenderEditFlowCardsPrioritizesDisplayName:

    def test_skill_display_takes_priority(self, js_content):
        assert "node.skill_display_name || node.skill" in js_content, (
            "_renderEditFlowCards 的 skillDisplay 应优先取 node.skill_display_name || node.skill"
        )


class TestSavePayloadSemanticsUnchanged:

    def test_save_payload_excludes_skill_display_name(self, js_content):
        payload_starts = []
        needle = "const nodesPayload = editNodes.filter(n => n.enabled).map((n, i, arr) => {"
        idx = 0
        while True:
            pos = js_content.find(needle, idx)
            if pos < 0:
                break
            payload_starts.append(pos)
            idx = pos + 1
        assert len(payload_starts) == 2, f"应有两处 nodesPayload（编辑保存 + 创建保存），实际 {len(payload_starts)}"
        for i, start in enumerate(payload_starts):
            section = js_content[start:start + 600]
            ret_start = section.find("return {")
            assert ret_start >= 0, f"第 {i + 1} 处 nodesPayload 缺少 return 语句"
            ret_section = section[ret_start:section.find("};", ret_start) + 2]
            assert "skill: n.skill" in ret_section, f"第 {i + 1} 处 nodesPayload 应含 skill: n.skill"
            assert "skill_display_name" not in ret_section, (
                f"第 {i + 1} 处 nodesPayload 不应含 skill_display_name（不改保存语义）: {ret_section}"
            )


class TestSyntaxValid:

    def test_no_syntax_errors(self, js_content):
        result = subprocess.run(
            ["node", "-e", "new Function(require('fs').readFileSync(process.argv[1],'utf8')); console.log('OK');", JS_PATH],
            capture_output=True, text=True, timeout=10
        )
        assert result.returncode == 0, f"JS 语法错误: {result.stderr}"
        assert "OK" in result.stdout, f"JS 语法验证未通过: {result.stderr}"
