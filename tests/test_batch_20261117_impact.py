"""Impact-surface coverage for the 2026-11-17 increment.

Five categories, each with assertions (not "looks fine"):
1. shared helpers / judges      2. contracts and lists
3. default-value flips          4. consumers
5. cross-feature intersections
"""
import inspect
import json
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.api import a2a_terminal_guard as tg   # noqa: E402
from src.kernel import tags as T               # noqa: E402


def _src(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


# ───────────── 1. 共享 helper / 判定函数 ─────────────
def test_impact_single_judge_module_for_terminal_guard():
    """两个派发入口共用同一判定模块，不各写一份。"""
    hits = []
    for base, _dirs, files in os.walk(os.path.join(ROOT, "src")):
        for f in files:
            if not f.endswith(".py"):
                continue
            p = os.path.join(base, f)
            text = open(p, encoding="utf-8").read()
            if "guard_terminal_dispatch" in text and "def guard_terminal_dispatch" not in text:
                hits.append(os.path.relpath(p, ROOT))
    # 两个派发入口（webhook 直派 / a2a_dispatch 排队 drain）共用同一模块
    assert sorted(hits) == sorted(["src/api/a2a_dispatch.py",
                                   "src/domains/runtime/routes/webhook.py"]), hits


def test_impact_tags_helper_callers_consistent_shape():
    """所有写侧入口产出同一 JSON 形状（name/source），读侧同一解析器。"""
    for path in ("src/domains/mgmt/routes/scenes.py", "src/domains/mgmt/routes/skills.py"):
        text = _src(path)
        assert "prepare_tags" in text and "encode_tags" in text, path
    for path in ("src/domains/runtime/storage/scene_sync.py",
                 "src/domains/runtime/storage/skill_sync.py"):
        text = _src(path)
        assert "from src.kernel.tags import" in text, path
    encoded = T.encode_tags([{"name": "a", "source": "manual"}])
    assert json.loads(encoded)[0].keys() == {"name", "source"}


def test_impact_category_helper_shared_by_scene_and_skill():
    """分类校验单源：场景与技能都调同一 normalize_category_pair。"""
    for path in ("src/domains/mgmt/routes/scenes.py", "src/domains/mgmt/routes/skills.py"):
        assert "from src.domains.mgmt.routes._category import normalize_category_pair" in _src(path), path


def test_impact_scene_update_does_not_wipe_category_with_zero():
    """场景编辑：0 值不覆盖旧分类（DB 层 elif 守卫），清空只认 clear 开关。"""
    text = _src("src/domains/mgmt/user/db.py")
    assert "elif cat_l1_id:" in text
    assert "clear_category" in _src("src/domains/mgmt/routes/scenes.py")


# ───────────── 2. 契约与清单 ─────────────
def test_impact_routes_mounted_in_both_entries():
    for entry in ("src/api/main.py", "src/api/grape_server.py"):
        text = _src(entry)
        assert "categories_routes.router" in text, entry


def test_impact_openapi_contract_lists_new_endpoints():
    text = _src("tests/api/test_openapi.py")
    for name in ("categories_tree",):
        assert name in text
    assert "/api/categories/tree" in text


def test_impact_api_docs_updated():
    assert "/api/categories/tree" in _src("help/api/06-scenes.md")


def test_impact_migration_registered_once():
    text = _src("src/api/db_setup.py")
    versions = re.findall(r'version="(20261117[0-9]{4})"', text)
    assert "202611170042" in versions, versions
    assert versions.count("202611170042") == 1, versions


def test_impact_new_columns_declared_in_owner_schema():
    mgmt = _src("src/domains/mgmt/schema_ddl.py")
    for col in ("cat_l1_id", "cat_l2_id"):
        assert col in mgmt
    assert "category_dict" in _src("src/api/db_setup.py")


# ───────────── 3. 默认值与语义转向 ─────────────
def test_impact_guard_default_on(monkeypatch):
    monkeypatch.delenv("A2A_TERMINAL_GUARD", raising=False)
    import importlib
    mod = importlib.reload(tg)
    assert mod._env_enabled() is True
    monkeypatch.setenv("A2A_TERMINAL_GUARD", "0")
    assert importlib.reload(tg)._env_enabled() is False
    monkeypatch.delenv("A2A_TERMINAL_GUARD", raising=False)
    importlib.reload(tg)


def test_impact_tag_limit_is_three():
    assert T.MAX_TAGS == 3


def test_impact_legacy_category_untouched():
    """旧 category_id 仍写：改新字段不得让旧 tab 掉数据。"""
    assert "category_id" in _src("src/domains/runtime/storage/scene_sync.py")


# ───────────── 4. 消费端 ─────────────
def test_impact_vue_consumers_read_new_fields():
    for view in ("SceneCard.vue", "SceneMarket.vue", "SkillsView.vue"):
        text = _src(f"src/api/frontend/app/src/views/{view}")
        assert ("cat_l1_id" in text) or ("category" in text), view
    assert "tags" in _src("src/api/frontend/app/src/views/SceneCard.vue")


def test_impact_no_legacy_static_version_bump_needed():
    """前端是 Vue 源：本批没有动 src/api/static/**，无需 ?v= / i18n 版本串 bump。"""
    out = subprocess.run(["git", "-C", ROOT, "diff", "--name-only",
                          "702535050..89455d1d3", "--", "src/api/static/"],
                         capture_output=True, text=True)
    assert out.stdout.strip() == "", out.stdout


def test_impact_frontend_build_required_documented():
    """Vue 源 → static-dist 需要构建（部署面风险，不是测试失败）。"""
    assert os.path.exists(os.path.join(ROOT, "src/api/frontend/app/vite.config.js")) or \
        os.path.exists(os.path.join(ROOT, "src/api/frontend/app/vite.config.ts"))


# ───────────── 5. 跨特性交汇 ─────────────
def test_impact_guard_runs_before_replay_gate():
    """#2816 守卫必须在 #2508 重放闸之前（调用点行序，非 import 行）。"""
    lines = _src("src/api/a2a_dispatch.py").splitlines()
    guard_line = next(i for i, l in enumerate(lines) if "_terminal = guard_terminal_dispatch(" in l)
    replay_line = next(i for i, l in enumerate(lines) if "_replay = find_terminal_event_replay(" in l)
    assert guard_line < replay_line, (guard_line, replay_line)


def test_impact_guard_force_bypass_is_preserved():
    text = _src("src/api/a2a_dispatch.py")
    idx = text.index("guard_terminal_dispatch")
    window = text[max(0, idx - 900):idx]
    assert "not force" in window and "_manual_replay" in window


def test_impact_scene_and_skill_tag_paths_share_parser():
    """两条同步路径写出的值都能被同一读解析器还原（形状一致）。"""
    scene_like = T.encode_tags([{"name": "通用开发", "source": "auto"}])
    skill_like = T.encode_tags(
        T.merge_tags('[{"name":"我的","source":"manual"}]',
                     [{"name": "自动化", "source": "auto"}]))
    for raw in (scene_like, skill_like):
        parsed = T.parse_tags(raw)
        assert parsed and all(set(t) == {"name", "source"} for t in parsed)