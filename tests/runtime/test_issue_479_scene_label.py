import json
import os
import re

import pytest

_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell")


def _read_file(rel_path):
    full = os.path.join(_STATIC_DIR, rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read()


class TestSceneLabelPriority:

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t1_01_no_hardcoded_scene_label_map(self):
        src = _read_file("js/pages/pipeline.js")
        assert "_sceneLabels" not in src, (
            "pipeline.js 仍存在写死的场景标签映射表 _sceneLabels，"
            "它会覆盖后端按 (scene_id, repo_key) 解析出的真实场景名（Issue #479 根因）"
        )

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t1_02_scene_name_takes_priority(self):
        src = _read_file("js/pages/pipeline.js")
        pattern = r"const sceneLabel = _sceneId \? \(p\.scene_name \|\| _sceneId\) : '—';"
        assert re.search(pattern, src), (
            "场景列 sceneLabel 的取值顺序应为 (p.scene_name || _sceneId)，"
            "保证后端真实场景名优先、仅在缺失时显示原始 ID"
        )

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t1_03_no_other_hardcoded_scene_label_lookup(self):
        src = _read_file("js/pages/pipeline.js")
        code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
        code = re.sub(r"//[^\n]*", "", code)
        for key in ("通用开发", "云原生", "IaC", "Agent开发", "Skill开发"):
            assert key not in code, f"pipeline.js 可执行代码中残留写死场景标签: {key}"


class TestLocaleCleanup:

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_t2_01_pipeline_locale_no_unused_scene_keys(self, lang):
        locale = json.loads(_read_file(f"locales/{lang}/pipeline.json"))
        for key in ("scene_default", "scene_cloud_native", "scene_iac",
                    "scene_agent_dev", "scene_skill_dev", "scene_api_skill_dev",
                    "scene_blog_publish"):
            assert key not in locale, (
                f"locales/{lang}/pipeline.json 中 {key} 已无代码引用（Issue #479 清理项）"
            )

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t2_02_pipeline_js_no_scene_i18n_reference(self):
        src = _read_file("js/pages/pipeline.js")
        assert "pipeline.scene_" not in src, "pipeline.js 仍引用已删除的 pipeline.scene_* i18n 键"

    def test_t2_03_other_pages_locale_keys_untouched(self):
        for lang in ("zh", "en"):
            tasks = json.loads(_read_file(f"locales/{lang}/tasks.json"))
            assert "scene_default_badge" in tasks, (
                f"locales/{lang}/tasks.json 的 scene_default_badge 被 Issue #479 清理误删"
            )

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_t2_04_dashboard_locale_no_unused_scene_keys(self, lang):
        locale = json.loads(_read_file(f"locales/{lang}/dashboard.json"))
        for key in ("scene_default", "scene_cloud_native", "scene_iac",
                    "scene_agent_dev", "scene_skill_dev", "scene_api_skill_dev",
                    "scene_blog_publish"):
            assert key not in locale, (
                f"locales/{lang}/dashboard.json 中 {key} 已无代码引用（#479 家族扫描清理项）"
            )


class TestBackendSceneNameContract:

    REPO_KEY = "gitcode:test-479-scene-label/repo"
    RENAMED = "【测试】开放能力SDK"

    @pytest.fixture(autouse=True)
    def _seed_and_cleanup(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene"
                " (scene_id, name, display_name, repo_key, nodes_json, is_active)"
                " VALUES ('default', ?, ?, ?, '[]', 1)",
                (self.RENAMED, self.RENAMED, self.REPO_KEY),
            )
            c.execute(
                "INSERT INTO events (repo_key, event_type, issue_id, title, status, scene_id, agent_type)"
                " VALUES (?, 'issue', '#479', 'UC7 scene_name contract', 'done', 'default', 'vod')",
                (self.REPO_KEY,),
            )
            db.commit()
        yield
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key = ?", (self.REPO_KEY,))
            c.execute(
                "DELETE FROM events WHERE repo_key = ? AND issue_id = '#479'",
                (self.REPO_KEY,),
            )
            db.commit()

    def test_t3_01_renamed_default_scene_returns_real_name(self):
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache
        from src.domains.runtime.routes.pipeline import get_pipeline

        invalidate_scene_cache()
        raw = get_pipeline(
            "test-479-scene-label", "repo", user={"auth_type": "session_token"}
        )
        pipes = []
        for key in ("active", "history"):
            v = raw.get(key)
            if isinstance(v, dict):
                pipes.append(v)
            elif isinstance(v, list):
                pipes.extend(v)
        assert pipes, "种入的 #479 事件未驱动出流水线条目"
        p = next((x for x in pipes if x.get("issue_id") == "#479"), pipes[0])
        assert p.get("scene_id") == "default"
        assert p.get("scene_name") == self.RENAMED, (
            "后端未返回改名后的真实场景名——前端 scene_name 优先修复的数据来源被破坏"
        )
    def test_t3_02_cross_scene_handoff_badge_contract(self):
        from src.domains.mgmt.pipeline_config import invalidate_scene_cache
        from src.domains.runtime.routes.pipeline import get_pipeline

        invalidate_scene_cache()
        raw = get_pipeline(
            "test-479-scene-label", "repo", user={"auth_type": "session_token"}
        )
        pipes = []
        for key in ("active", "history"):
            v = raw.get(key)
            if isinstance(v, dict):
                pipes.append(v)
            elif isinstance(v, list):
                pipes.extend(v)
        assert pipes
        p = pipes[0]
        stages = p.get("stages") or []
        ev = next((s.get("latest_event") for s in stages
                   if s.get("latest_event")), None)
        assert ev is not None, "种入的事件未挂到任何节点，latest_event 缺失（软断言升级为硬断言）"
        assert ev.get("scene_id") == "default", "latest_event 丢失事件级 scene_id"
        assert ev.get("scene_name") == self.RENAMED, (
            "latest_event.scene_name 未按 (scene_id, repo_key) 解析真实场景名"
        )

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_03_frontend_badge_prefers_scene_name(self):
        src = _read_file("js/pages/pipeline.js")
        pattern = r"crossSceneName = ev\.scene_name \|\| ev\.scene_id \|\| '';"
        assert re.search(pattern, src), (
            "_renderCrossSceneBadge 应取 ev.scene_name || ev.scene_id（真实场景名优先）"
        )

    @pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
    def test_t3_04_autopilot_scene_dropdown_prefers_display_name(self):
        src = _read_file("js/pages/autopilot.js")
        pattern = r"_esc\(s\.display_name \|\| s\.name \|\| s\.id \|\| ''\)"
        assert re.search(pattern, src), (
            "autopilot 派发弹窗场景下拉应优先显示 display_name（与其他页面一致）"
        )
        pattern_val = r"'option value=\"' \+ _esc\(s\.id \|\| s\.scene_id \|\| ''\)"
        assert re.search(re.escape("_esc(s.id || s.scene_id || '')"), src), (
            "下拉 value 必须保持场景 ID（展示名仅用于显示）"
        )

    def test_t3_05_get_scenes_returns_display_name(self):
        from src.domains.mgmt.pipeline_config import get_scenes, invalidate_scene_cache
        from src.kernel.session_manager import db, db_lock

        invalidate_scene_cache()
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene"
                " (scene_id, name, display_name, repo_key, nodes_json, is_active)"
                " VALUES ('ap-479', 'ap-name-479', 'ap-display-479', ?, '[]', 1)",
                (self.REPO_KEY,),
            )
            db.commit()
        try:
            scenes = get_scenes(repo_key=self.REPO_KEY)
            ap = next((s for s in scenes if s.get("id") == "ap-479"), None)
            assert ap is not None, "种入的 ap-479 场景未出现在 get_scenes 结果中"
            assert ap.get("display_name") == "ap-display-479", (
                "get_scenes 未返回 display_name——autopilot 下拉修复的数据来源缺失"
            )
        finally:
            with db_lock:
                c = db.cursor()
                c.execute(
                    "DELETE FROM devops_pipeline_scene WHERE repo_key = ? AND scene_id = 'ap-479'",
                    (self.REPO_KEY,),
                )
                db.commit()
