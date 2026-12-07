"""Issue #5431 — 安装事实源修复回归（plugin_state / 技能来源标注）。

缺陷：两处查询误查市场表 `grape_t_plugin`（该表 status 枚举仅
active/superseded/revoked，`status='installed'` 永不命中），导致
- `plugin_state.get_installed_plugins` 兜底链恒空；
- `/api/plugins/{name}/skills` 的 `annotated` 恒 false。

测试 seam（公开接口）：
- `registry.install_plugin(manifest)`（安装入口）
- `plugin_state.get_installed_plugins(repo_key)`（能力清单兜底链）
- `registry.plugin_skill_source_map()`（技能来源标注映射）
- `routes.plugins.runtime_plugin_bundled_skills_api(name, user)`（捆绑技能 API）
"""
import json
import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.plugins import registry  # noqa: E402
from src.domains.runtime.engine import plugin_state  # noqa: E402

TEST_REPO = "gitcode:issue5431/test-repo"
_NAME_PREFIX = "issue5431-"


def _manifest(name, display_name="", skill_name=""):
    m = {
        "name": name,
        "version": "1.0.0",
        "display_name": display_name or name,
        "description": f"{name} 能力说明",
        "bundled_skills": [],
    }
    if skill_name:
        m["bundled_skills"] = [{
            "skill_name": skill_name,
            "display_name": skill_name,
            "description": "bundle skill",
            "agent_type": "auto",
        }]
    return m


@pytest.fixture(autouse=True)
def _isolate():
    """隔离：无 B5 物化表、清缓存、清本 Issue 测试数据。"""
    plugin_state.invalidate_plugin_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DROP TABLE IF EXISTS installed_plugins")
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id IN "
                  "(SELECT id FROM grape_t_plugin_registry WHERE name LIKE ?)",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE ?",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE ?", (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM skill WHERE skill_name LIKE ?", (_NAME_PREFIX + "%",))
        db.commit()
    yield
    plugin_state.invalidate_plugin_cache()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_plugin_skill WHERE plugin_id IN "
                  "(SELECT id FROM grape_t_plugin_registry WHERE name LIKE ?)",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin_registry WHERE name LIKE ?",
                  (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM grape_t_plugin WHERE name LIKE ?", (_NAME_PREFIX + "%",))
        c.execute("DELETE FROM skill WHERE skill_name LIKE ?", (_NAME_PREFIX + "%",))
        db.commit()


def _install(name, skill_name=""):
    out = registry.install_plugin(_manifest(name, skill_name=skill_name))
    assert out["ok"], out
    return out


def _insert_market_row(name, status="installed", display_name=""):
    """模拟市场表行（生产枚举 active/superseded/revoked，此处写入 installed 以暴露误查）。"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_plugin (id, name, version, display_name, description, "
            "scope, owner_id, status) VALUES (?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, name, "1.0.0", display_name or name,
             f"{name} 市场说明", "user", "", status))
        db.commit()


def test_install_then_plugin_state_fallback_returns_installed():
    """install 成功后：plugin_state 兜底链返回非空清单（读安装注册表）。"""
    _install("issue5431-basic")
    items = plugin_state.get_installed_plugins(TEST_REPO)
    names = [i["name"] for i in items]
    assert "issue5431-basic" in names
    item = next(i for i in items if i["name"] == "issue5431-basic")
    assert item["status"] == "installed"
    assert item["source"] == "grape_t_plugin_registry"


def test_market_row_is_not_install_fact():
    """市场表行（即便 status 被写成 installed）不构成安装事实。"""
    _insert_market_row("issue5431-market-only", status="installed")
    items = plugin_state.get_installed_plugins(TEST_REPO)
    assert "issue5431-market-only" not in [i["name"] for i in items]


def test_install_then_source_map_annotates_skill():
    """install 成功后：source_map 命中捆绑技能（读安装注册表 JOIN）。"""
    _install("issue5431-bundle", skill_name="issue5431-skill-a")
    source_map = registry.plugin_skill_source_map()
    assert source_map.get("issue5431-skill-a") == "issue5431-bundle"


def test_skills_api_annotated_true_after_install():
    """install 成功后：/api/plugins/{name}/skills 的 annotated=true。"""
    from src.domains.mgmt.routes.plugins import runtime_plugin_bundled_skills_api
    _install("issue5431-api", skill_name="issue5431-skill-b")
    body = runtime_plugin_bundled_skills_api("issue5431-api", user={"id": 1})
    skills = body["skills"]
    assert skills, body
    assert all(s["annotated"] is True for s in skills), json.dumps(body, ensure_ascii=False)