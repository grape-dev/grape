import re
from pathlib import Path

import pytest

from src.domains.runtime.routes.runtime import AGENT_TAGS, _apply_tag_rules
from src.domains.runtime.engine.engine_select import KNOWN_AGENT_ROLES

_RT_PATH = (Path(__file__).resolve().parent.parent
            / "src" / "domains" / "runtime" / "routes" / "runtime.py")
_LINK_JS = (Path(__file__).resolve().parent.parent
            / "src" / "api" / "frontend" / "app" / "src" / "views" / "runtime-tag-link.js")
_ZH_RUNTIMES = (Path(__file__).resolve().parent.parent
                / "src" / "api" / "frontend" / "shell" / "locales" / "zh" / "runtimes.json")

_RT_VUE = (Path(__file__).resolve().parent.parent
           / "src" / "api" / "frontend" / "app" / "src" / "views" / "RuntimesView.vue")


@pytest.fixture(scope="module")
def _vue():
    return _RT_VUE.read_text(encoding="utf-8")


def _extract_list(src: str, var: str) -> list:
    m = re.search(var + r"\s*=\s*\[([^\]]*)\]", src)
    assert m, f"{var} not found in {_RT_VUE.name}"
    return [a or b for a, b in re.findall(r"'([^']+)'|\"([^\"]+)\"", m.group(1))]


class TestBackendTagRules:
    def test_chat_in_agent_tags(self):
        assert "chat" in AGENT_TAGS
        assert AGENT_TAGS == {"vod", "issue", "coding", "qa", "sre", "chat"}

    def test_agent_tags_single_source(self):
        assert AGENT_TAGS is KNOWN_AGENT_ROLES, "AGENT_TAGS 与 KNOWN_AGENT_ROLES 已分叉"

    def test_six_roles_collapse_to_all(self):
        assert _apply_tag_rules(["vod", "issue", "coding", "qa", "sre", "chat"]) == ["all"]

    def test_five_roles_not_collapsed(self):
        assert _apply_tag_rules(["vod", "issue", "coding", "qa", "sre"]) == \
            ["coding", "issue", "qa", "sre", "vod"]

    def test_all_mutually_exclusive_with_roles(self):
        assert _apply_tag_rules(["all", "chat"]) == ["chat"]
        assert _apply_tag_rules(["all", "chat", "sre"]) == ["chat", "sre"]

    def test_chat_saved_and_roundtrip(self):
        assert _apply_tag_rules(["chat"]) == ["chat"]
        assert _apply_tag_rules(["all"]) == ["all"]

    def test_empty_allowed_no_auto_all(self):
        assert _apply_tag_rules([]) == []


class TestFrontendDomainReconciliation:

    def test_rt_tag_options_matches_backend(self, _vue):
        opts = _extract_list(_vue, "const RT_TAG_OPTIONS")
        assert "chat" in opts
        assert set(opts) == AGENT_TAGS | {"all"}

    def test_on_change_agent_cbs_matches_backend(self, _vue):
        link = _LINK_JS.read_text(encoding="utf-8")
        m = re.search(r"export const ALL_ROLES = \[([^\]]+)\]", link)
        assert m, "runtime-tag-link.js 里应有 ALL_ROLES"
        cbs = re.findall(r"'([^']+)'", m.group(1))
        assert set(cbs) == AGENT_TAGS, f"ALL_ROLES {cbs} != backend AGENT_TAGS {AGENT_TAGS}"
        assert "export function toPayload" in link
        assert "const ALL_ROLES = [" not in _vue, "Vue 不得再内联角色全集"

    def test_scene_default_roles_contain_chat(self, _vue):
        m = re.search(r"sceneTags\.length === 0\)\s*\n\s*return \[([^\]]+)\]", _vue)
        assert m, "sceneAvailableRoles default list not found"
        roles = re.findall(r"'([^']+)'", m.group(1))
        assert set(roles) == AGENT_TAGS | {"all"}

    def test_tag_colors_and_labels_cover_domain(self, _vue):
        m = re.search(r"const RT_TAG_COLORS = \{([^}]*)\}", _vue)
        assert m, "RT_TAG_COLORS not found"
        colors = re.findall(r"(\w+):\s*'(?:#|var\(--rtv-tg-)", m.group(1))
        for tag in AGENT_TAGS | {"all"}:
            assert tag in colors, f"RT_TAG_COLORS missing {tag}"
        m2 = re.search(r"function rtTagLabel\(tg\)[^\{]*\{.*?\{([^}]*)\}\[tg\]", _vue, re.S)
        assert m2, "rtTagLabel map not found"
        labels = re.findall(r"(\w+):", m2.group(1))
        assert "chat" in labels, "rtTagLabel missing chat"

    def test_domain_within_known_agent_roles(self):
        assert AGENT_TAGS <= KNOWN_AGENT_ROLES




class TestDerivedRowsSurviveTagWrite:

    def test_delete_statement_keeps_colon_namespace(self):
        src = _RT_PATH.read_text(encoding="utf-8")
        m = re.search(r'def set_runtime_tags.*?(?=\n@router\.)', src, re.S)
        assert m, "set_runtime_tags 未找到"
        body = m.group(0)
        deletes = [ln for ln in body.splitlines() if "DELETE FROM engine_capabilities" in ln]
        assert deletes, "set_runtime_tags 里应有 engine_capabilities 的清理语句"
        joined = body.replace("\n", " ")
        assert re.search(
            r"DELETE FROM engine_capabilities\s+WHERE runtime_id=\?\s+AND tag NOT LIKE '%:%'", joined
        ), "PUT 的 DELETE 必须限定平铺行（AND tag NOT LIKE '%:%'），否则会清掉派生行"

    def test_derived_rows_survive_same_delete(self, tmp_path):
        import sqlite3

        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE engine_capabilities (runtime_id INT, tag TEXT, enabled INT)")
        con.executemany(
            "INSERT INTO engine_capabilities VALUES (?,?,1)",
            [(7, "chat"), (7, "sre"), (7, "engine:hermes"), (7, "scene:default"), (7, "scope:user")],
        )
        con.execute("DELETE FROM engine_capabilities WHERE runtime_id=? AND tag NOT LIKE '%:%'", (7,))
        left = sorted(r[0] for r in con.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=7"))
        assert left == ["engine:hermes", "scene:default", "scope:user"], left


class TestFrontendAllRoleLinkage:

    def _link(self):
        return _LINK_JS.read_text(encoding="utf-8")

    def test_rules_live_in_pure_module(self):
        link = self._link()
        for fn in ("isAllChecked", "isChecked", "toggle", "toPayload", "visibleRoles", "initialRoles"):
            assert f"export function {fn}" in link, f"缺少纯函数 {fn}"

    def test_visible_roles_basis_not_fixed_six(self):
        link = self._link()
        assert "export function visibleRoles" in link
        body = re.search(r"export function isAllChecked.*?\n\}", link, re.S).group(0)
        assert "visibleRoles(visible)" in body, "全选判定必须基于可勾集合，不能写死六档"

    def test_vue_delegates_and_does_not_inline_rules(self, _vue):
        assert "from './runtime-tag-link.js'" in _vue
        assert re.search(r"toggleRoleTag\(edAgentTags\.value", _vue), "勾选必须走 toggleRoleTag"
        assert re.search(r"toPayload\(edAgentTags\.value", _vue), "保存必须走 toPayload"
        assert "agents.length === 6" not in _vue, "不得再写死六档折叠判定"


class TestSingleDescWording:

    def test_zh_single_desc_without_jin(self):
        import json

        zh = json.loads(_ZH_RUNTIMES.read_text(encoding="utf-8"))
        val = zh["tag"]["single_desc"]
        assert val == "{{label}} 角色", val
        assert "仅" not in val

    def test_domain_single_source_both_writers(self):
        from src.domains.runtime.public import role_tag_domain
        import inspect
        from src.domains.mgmt.routes import settings as S
        src = inspect.getsource(S.add_engine_tag)
        assert "role_tag_domain" in src, "settings 添加标签必须复用 role_tag_domain()"
        assert '"vod"' not in src, "不应再出现硬编码值域字面量"
        domain = [r for r in role_tag_domain() if r != "all"]
        assert set(domain) == {"chat", "coding", "issue", "qa", "sre", "vod"}, domain


class TestDisabledPredicateConsistency:

    def test_inventory_and_guard_share_domain(self):
        from src.domains.runtime.public import role_caps_inventory, removing_leaves_no_role, role_tag_domain
        import inspect
        from src.domains.runtime import public as P
        dom = set(role_tag_domain())
        assert dom == {"all", "chat", "coding", "issue", "qa", "sre", "vod"}, dom
        inv_src = inspect.getsource(P.role_caps_inventory)
        assert "role_tag_domain()" in inv_src, "统计必须走角色值域"
        assert "NOT LIKE" not in inv_src, "不应再用 NOT LIKE 前缀通配（索引失效且口径不一致）"
        assert "role_tag_domain()" in inspect.getsource(removing_leaves_no_role) or \
               "KNOWN_AGENT_ROLES" in inspect.getsource(removing_leaves_no_role)

