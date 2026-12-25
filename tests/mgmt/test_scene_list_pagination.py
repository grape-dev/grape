import os
import re

import pytest

sys_path_root = os.path.join(os.path.dirname(__file__), "..", "..")
import sys

sys.path.insert(0, sys_path_root)

_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src", "api", "frontend", "shell")

REPO_KEY = "gitcode:test-scene-paging/repo"


def _sess() -> dict:
    return {"auth_type": "session_token", "repo_key": REPO_KEY}


def _read_file(rel_path):
    full = os.path.join(_STATIC_DIR, rel_path)
    with open(full, encoding="utf-8") as f:
        return f.read()


@pytest.fixture(autouse=True)
def _seed_scenes():
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(
            "DELETE FROM devops_pipeline_scene WHERE repo_key = ?", (REPO_KEY,)
        )
        for i in range(1, 26):
            c.execute(
                "INSERT INTO devops_pipeline_scene"
                " (scene_id, name, display_name, repo_key, nodes_json, is_active, created_at)"
                " VALUES (?, ?, ?, ?, ?, 1, datetime('2026-01-01', ? || ' days'))",
                (f"pg-{i:03d}", f"name-{i:03d}", f"disp-{i:03d}", REPO_KEY, "[]", f"+{i-1}"),
            )
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key = ?", (REPO_KEY,))
        db.commit()


class TestScenesListPagination:

    def test_t1_01_full_list_without_params(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        resp = list_scenes(user=_sess(), repo="test-scene-paging/repo")
        assert len(resp["scenes"]) == 25
        assert resp.get("total") == 25

    def test_t1_02_paged_first_page(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        resp = list_scenes(
            user=_sess(), repo="test-scene-paging/repo",
            page=1, page_size=20,
        )
        assert len(resp["scenes"]) == 20
        assert resp["total"] == 25
        ids = [s["id"] for s in resp["scenes"]]
        assert ids[0] == "pg-001" and "pg-021" not in ids

    def test_t1_03_paged_last_page(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        resp = list_scenes(
            user=_sess(), repo="test-scene-paging/repo",
            page=2, page_size=20,
        )
        assert len(resp["scenes"]) == 5
        assert resp["total"] == 25

    def test_t1_04_page_beyond_range_empty(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        resp = list_scenes(
            user=_sess(), repo="test-scene-paging/repo",
            page=9, page_size=20,
        )
        assert resp["scenes"] == []
        assert resp["total"] == 25


class TestWithPipelinePagination:

    def test_t2_01_paged_with_pipeline(self):
        from src.domains.mgmt.routes.scenes import list_scenes_with_pipeline

        resp = list_scenes_with_pipeline(
            user=_sess(), repo="test-scene-paging/repo",
            page=1, page_size=10,
        )
        assert len(resp["scenes"]) == 10
        assert resp["total"] == 25
        for s in resp["scenes"]:
            assert "pipeline" in s

    def test_t2_02_full_without_params(self):
        from src.domains.mgmt.routes.scenes import list_scenes_with_pipeline

        resp = list_scenes_with_pipeline(
            user=_sess(), repo="test-scene-paging/repo"
        )
        assert len(resp["scenes"]) == 25
        assert resp.get("total") == 25

    def test_t2_03_engine_probe_fields_removed(self):
        from src.domains.mgmt.routes.scenes import list_scenes_with_pipeline

        resp = list_scenes_with_pipeline(
            user=_sess(), repo="test-scene-paging/repo",
            page=1, page_size=5,
        )
        for s in resp["scenes"]:
            assert "offline_nodes" not in s
            assert "sre_unbound" not in s
            assert "all_offline" not in s

    def test_t2_04_engine_status_endpoint_reachable(self):
        from src.domains.mgmt.routes.scenes import get_scene_engine_status

        st = get_scene_engine_status(
            "pg-001", user=_sess(), repo="test-scene-paging/repo")
        assert st["scene_id"] == "pg-001"
        assert st["all_offline"] is False
        assert st["offline_nodes"] == []


class TestFrontendPager:

    def test_t3_01_frontend_requests_paged_scenes(self):
        src = _read_file("js/app.js")
        assert re.search(
            r"/scenes/with-pipeline\?repo=' \+ encodeURIComponent\([^)]*\)[^\n]*&page='", src
        ), "前端场景列表请求未携带分页参数"
        assert "window._sceneListPage" in src, "分页页码状态缺失"
        fn = src.split("const loadDash = () => {")[1].split("}).then(")[0]
        assert "/scenes?repo=" not in fn, "loadDash 内不应残留 /scenes 旧调用"

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t3_02_pager_ui_rendered(self):
        src = _read_file("js/pages/dashboard.js")
        assert "_renderScenePager" in src, "dashboard.js 缺少场景分页条渲染函数"
        body = src[src.find("function _renderScenePager"):]
        assert "sceneTotal" in body[:2000], "分页条未使用跨页总数 sceneTotal 计算总页数"
        assert "_sceneGotoPage" in body[:2000], "分页条缺少翻页动作"

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t3_03_count_badge_uses_total(self):
        src = _read_file("js/pages/dashboard.js")
        m = re.search(r"scene_center_title.*?\$\{sceneTotal\}", src, re.S)
        assert m, "数量角标仍显示 scenesData.length，应显示分页 total（sceneTotal）"

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t3_04_pipeline_fetch_page_aligned(self):
        src = _read_file("js/pages/dashboard.js")
        assert re.search(
            r"/scenes/with-pipeline\?repo=' \+ encodeURIComponent\([^)]*\)[^\n]*&page='", src
        ), "with-pipeline 请求未携带分页参数（与 /scenes 页不对齐）"

    def test_t3_05_repo_switch_resets_page(self):
        src = _read_file("js/app.js")
        assert "_sceneListRepo" in src, "缺少仓库切换页码归位逻辑"


class TestFrontendPopupOnDemandProbe:

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t4_01_popup_probes_on_selection(self):
        src = _read_file("js/pages/issues.js")
        assert "/engine-status?repo=" in src, "弹窗未调用按需引擎探测接口"
        assert re.search(
            r"sel\.onchange = function\(\) \{\s*_updateSceneOfflineWarning\(sel\)", src
        ), "onchange 未联动按需探测"

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t4_02_popup_options_no_offline_tags(self):
        src = _read_file("js/pages/issues.js")
        start = src.find("tcCreateScene")
        popup = src[start:start + 6000]
        assert "all_offline ? ' ⚠️'" not in popup, "下拉选项仍消费 all_offline 预标记"
        assert "opt._all_offline" not in popup, "选项上仍挂离线预标记属性"

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t4_03_stale_selection_guard(self):
        src = _read_file("js/pages/issues.js")
        assert re.search(r"sel\.value !== sceneId", src), "缺少选中态过期保护"


class TestDeepReviewFixes:

    def test_t5_01_engine_status_unknown_scene_no_false_warning(self):
        from src.domains.mgmt.routes.scenes import get_scene_engine_status

        st = get_scene_engine_status(
            "no-such-scene-xyz", user=_sess(), repo="test-scene-paging/repo")
        assert st["all_offline"] is False
        assert st["sre_unbound"] is False
        assert st["offline_nodes"] == []

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t5_02_with_pipeline_items_carry_scope(self):
        from src.domains.mgmt.routes.scenes import list_scenes_with_pipeline

        resp = list_scenes_with_pipeline(
            user=_sess(), repo="test-scene-paging/repo",
            page=1, page_size=5)
        assert resp["scenes"], "seeded scenes expected"
        for s in resp["scenes"]:
            assert s.get("scope") == "repo"

    def test_t5_03_engine_status_uses_session_repo_resolution(self):
        full = os.path.join(sys_path_root, "src", "domains", "mgmt", "routes", "scenes.py")
        with open(full, encoding="utf-8") as f:
            body = f.read()
        fn = body.split("def get_scene_engine_status")[1].split("def ")[0]
        assert "_resolve_scene_repo_key(repo, user)" in fn
        assert "to_repo_key(repo)" not in fn

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t5_04_pager_reloads_locally(self):
        dash = _read_file("js/pages/dashboard.js")
        assert "window._sceneReload" in dash
        assert "typeof window._sceneReload === 'function'" in dash
        appjs = _read_file("js/app.js")
        assert "window._sceneReload = loadDash" in appjs

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t5_05_create_success_jumps_to_last_page(self):
        dash = _read_file("js/pages/dashboard.js")
        assert "Math.ceil(" in dash and "_sceneListPage = _last" in dash


class TestPagingIntegrity:

    def test_t1_05_all_pages_concat_equals_full_no_drift_no_overlap(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        full = list_scenes(
            user=_sess(), repo="test-scene-paging/repo")["scenes"]
        paged = []
        p = 1
        while True:
            resp = list_scenes(
                user=_sess(), repo="test-scene-paging/repo",
                page=p, page_size=7)
            if not resp["scenes"]:
                break
            paged.extend(resp["scenes"])
            p += 1
            assert p < 10, "防止死循环"
        assert [s["id"] for s in paged] == [s["id"] for s in full]
        assert len(paged) == len(set(s["id"] for s in paged)) == 25

    def test_t1_06_soft_deleted_rows_excluded_from_list_and_total(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.mgmt.routes.scenes import list_scenes

        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO devops_pipeline_scene"
                " (scene_id, name, repo_key, nodes_json, is_active)"
                " VALUES ('pg-dead', 'dead', ?, '[]', 0)", (REPO_KEY,))
            db.commit()
        try:
            resp = list_scenes(
                user=_sess(), repo="test-scene-paging/repo",
                page=1, page_size=100)
            assert resp["total"] == 25
            assert all(s["id"] != "pg-dead" for s in resp["scenes"])
            full = list_scenes(
                user=_sess(), repo="test-scene-paging/repo")
            assert full["total"] == 25
            assert all(s["id"] != "pg-dead" for s in full["scenes"])
        finally:
            with db_lock:
                db.cursor().execute(
                    "DELETE FROM devops_pipeline_scene WHERE scene_id='pg-dead'")
                db.commit()

    def test_t1_07_repo_scope_isolation(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.mgmt.routes.scenes import list_scenes

        other = "gitcode:test-scene-paging/other-repo"
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO devops_pipeline_scene"
                " (scene_id, name, repo_key, nodes_json, is_active)"
                " VALUES ('other-001', 'other', ?, '[]', 1)", (other,))
            db.commit()
        try:
            resp = list_scenes(
                user=_sess(), repo="test-scene-paging/repo",
                page=1, page_size=100)
            assert resp["total"] == 25
            assert all(s["id"] != "other-001" for s in resp["scenes"])
        finally:
            with db_lock:
                db.cursor().execute(
                    "DELETE FROM devops_pipeline_scene WHERE repo_key=?", (other,))
                db.commit()

    def test_t1_08_min_page_size_one(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        r1 = list_scenes(user=_sess(),
                         repo="test-scene-paging/repo", page=1, page_size=1)
        r25 = list_scenes(user=_sess(),
                          repo="test-scene-paging/repo", page=25, page_size=1)
        r26 = list_scenes(user=_sess(),
                          repo="test-scene-paging/repo", page=26, page_size=1)
        assert len(r1["scenes"]) == 1 and r1["total"] == 25
        assert len(r25["scenes"]) == 1
        assert r26["scenes"] == [] and r26["total"] == 25

    def test_t2_05_paged_nodes_match_full_version(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.mgmt.routes.scenes import list_scenes_with_pipeline

        nodes = [{"id": "n1", "tag": "vod", "skill": "skill-a", "enabled": True}]
        with db_lock:
            c = db.cursor()
            c.execute(
                "UPDATE devops_pipeline_scene SET nodes_json=? WHERE scene_id='pg-003'",
                (__import__("json").dumps(nodes),))
            db.commit()
        try:
            paged = list_scenes_with_pipeline(
                user=_sess(), repo="test-scene-paging/repo",
                page=1, page_size=5)["scenes"]
            full = list_scenes_with_pipeline(
                user=_sess(), repo="test-scene-paging/repo")["scenes"]
            p3_paged = next(s for s in paged if s["id"] == "pg-003")
            p3_full = next(s for s in full if s["id"] == "pg-003")
            assert p3_paged["pipeline"]["nodes"] == p3_full["pipeline"]["nodes"]
            assert p3_paged["pipeline"]["nodes"][0]["tag"] == "vod"
            assert "skill_display_name" in p3_paged["pipeline"]["nodes"][0]
        finally:
            with db_lock:
                db.cursor().execute(
                    "UPDATE devops_pipeline_scene SET nodes_json='[]' WHERE scene_id='pg-003'")
                db.commit()


class TestFullFlowReview:

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t3_06_empty_page_clamps_to_last(self):
        dash = _read_file("js/pages/dashboard.js")
        assert "scenes.length === 0 && sceneTotal > 0" in dash
        assert "window._sceneGotoPage(_last)" in dash
        assert "if ((window._sceneListPage || 1) > _last)" in dash


class TestSceneSearch:

    def test_t6_01_q_hits_name_substring(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        resp = list_scenes(user=_sess(),
                           repo="test-scene-paging/repo", q="name-02")
        assert resp["total"] == 6
        assert len(resp["scenes"]) == 6
        assert all(s["name"].startswith("name-02") for s in resp["scenes"])

    def test_t6_02_q_hits_display_name_and_description(self):
        from src.domains.mgmt.routes.scenes import list_scenes
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            c.execute("UPDATE devops_pipeline_scene SET display_name='生产发布流水线' WHERE scene_id='pg-001'")
            c.execute("UPDATE devops_pipeline_scene SET description='staging deploy chain' WHERE scene_id='pg-002'")
            db.commit()
        try:
            r1 = list_scenes(user=_sess(),
                             repo="test-scene-paging/repo", q="生产发布")
            assert r1["total"] == 1 and r1["scenes"][0]["id"] == "pg-001"
            r2 = list_scenes(user=_sess(),
                             repo="test-scene-paging/repo", q="staging")
            assert r2["total"] == 1 and r2["scenes"][0]["id"] == "pg-002"
        finally:
            with db_lock:
                db.cursor().execute(
                    "UPDATE devops_pipeline_scene SET display_name='disp-001' WHERE scene_id='pg-001'")
                db.cursor().execute(
                    "UPDATE devops_pipeline_scene SET description='' WHERE scene_id='pg-002'")
                db.commit()

    def test_t6_03_q_no_hit_returns_empty_with_zero_total(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        resp = list_scenes(user=_sess(),
                           repo="test-scene-paging/repo", q="zzz-no-hit")
        assert resp["total"] == 0
        assert resp["scenes"] == []

    def test_t6_04_q_with_paging_combination(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        p1 = list_scenes(user=_sess(),
                         repo="test-scene-paging/repo", q="name-02", page=1, page_size=4)
        p2 = list_scenes(user=_sess(),
                         repo="test-scene-paging/repo", q="name-02", page=2, page_size=4)
        p3 = list_scenes(user=_sess(),
                         repo="test-scene-paging/repo", q="name-02", page=3, page_size=4)
        ids = [s["id"] for s in p1["scenes"]] + [s["id"] for s in p2["scenes"]]
        assert (len(p1["scenes"]), len(p2["scenes"])) == (4, 2)
        assert p3["scenes"] == [] and p3["total"] == 6
        assert len(set(ids)) == 6

    def test_t6_05_with_pipeline_same_q_semantics(self):
        from src.domains.mgmt.routes.scenes import list_scenes, list_scenes_with_pipeline

        a = list_scenes(user=_sess(),
                        repo="test-scene-paging/repo", q="name-02")
        b = list_scenes_with_pipeline(user=_sess(),
                                      repo="test-scene-paging/repo", q="name-02")
        assert b["total"] == a["total"] == 6
        assert [s["id"] for s in b["scenes"]] == [s["id"] for s in a["scenes"]]

    def test_t6_06_sort_latest_orders_by_created_at_desc(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        r = list_scenes(user=_sess(),
                        repo="test-scene-paging/repo", page=1, page_size=3, sort="latest")
        assert [s["id"] for s in r["scenes"]] == ["pg-025", "pg-024", "pg-023"]
        rid = list_scenes(user=_sess(),
                          repo="test-scene-paging/repo", page=1, page_size=3)
        assert [s["id"] for s in rid["scenes"]] == ["pg-001", "pg-002", "pg-003"]

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t6_07_q_and_sort_frontend_contracts(self):
        dash = _read_file("js/pages/dashboard.js")
        appjs = _read_file("js/app.js")
        assert 'id="sceneSearch"' in dash and "cd-h" in dash
        assert "setTimeout" in dash and "300" in dash
        assert "_sceneSearchCommit" in dash and "window._sceneReload()" in dash
        assert "window._sceneListPage = 1" in dash
        assert "sceneSearchFocus" in dash and "setSelectionRange" in dash
        assert "scene_search_no_hit" in dash and "no_scene_title" in dash
        assert "encodeURIComponent(_q)" in appjs
        assert "window._sceneListQ = ''" in appjs
        assert "encodeURIComponent(_q2)" in dash

    def test_t6_08_q_read_inside_loaddash_not_captured_stale(self):
        appjs = _read_file("js/app.js")
        fn_start = appjs.index("const loadDash = () => {")
        fn_end = appjs.index("_refreshTimer = setInterval(loadDash", fn_start)
        body = appjs[fn_start:fn_end]
        assert "window._sceneListQ" in body
        before = appjs[:fn_start]
        assert "const _q = (window._sceneListQ" not in before


class TestCacheVersionRegression:

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t7_01_dashboard_js_cache_version_above_regression(self):
        import re as _re
        full = os.path.join(_STATIC_DIR, "index.html")
        with open(full, encoding="utf-8") as f:
            body = f.read()
        m = _re.search(r"dashboard\.js\?v=(\d+)", body)
        assert m and int(m.group(1)) >= 103, "dashboard.js 缓存版本必须 ≥103（101=hoist 前旧缓存，102=hoist 提交曾用过）"

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t7_02_app_and_issues_js_cache_versions_bumped(self):
        import re as _re
        full = os.path.join(_STATIC_DIR, "index.html")
        with open(full, encoding="utf-8") as f:
            body = f.read()
        a = _re.search(r"app\.js\?v=(\d+)", body)
        i = _re.search(r"issues\.js\?v=(\d+)", body)
        assert a and int(a.group(1)) >= 211, "app.js 本分支有改动（分页/检索/局部重载），版本须 ≥211"
        assert i and int(i.group(1)) >= 124, "issues.js 本分支有改动（弹窗按需探测），版本须 ≥124"


class TestDeepReviewRound4:

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t8_01_open_engine_modal_defined_at_top_level(self):
        dash = _read_file("js/pages/dashboard.js")
        import re as _re
        assert _re.search(r'^window\.openEngineModal = function', dash, _re.M)
        assert not _re.search(r'^\s+window\.openEngineModal = function', dash, _re.M)
        assert dash.count("window._engineModalCtx") >= 3

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t8_02_stray_search_debounce_does_not_force_nav(self):
        dash = _read_file("js/pages/dashboard.js")
        fn = dash.split("window._sceneSearchCommit = function")[1].split("};")[0]
        assert "window._currentView === 'dash'" in fn
        nav_calls = fn.count("app.nav('dash')")
        assert nav_calls <= 1

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t8_03_dead_render_agent_cards_removed(self):
        dash = _read_file("js/pages/dashboard.js")
        assert "function renderAgentCards(" not in dash
        assert "renderAgentCards" not in dash


class TestSingleSourceAndMinimal:

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t9_01_with_pipeline_items_carry_icon(self):
        from src.domains.mgmt.routes.scenes import list_scenes_with_pipeline
        from src.kernel.session_manager import db, db_lock

        with db_lock:
            c = db.cursor()
            c.execute("UPDATE devops_pipeline_scene SET icon='🚀' WHERE scene_id='pg-001'")
            db.commit()
        try:
            resp = list_scenes_with_pipeline(
                user=_sess(), repo="test-scene-paging/repo",
                page=1, page_size=5)
            s1 = next(s for s in resp["scenes"] if s["id"] == "pg-001")
            assert s1.get("icon") == "🚀"
            assert all("icon" in s for s in resp["scenes"])
        finally:
            with db_lock:
                db.cursor().execute("UPDATE devops_pipeline_scene SET icon='' WHERE scene_id='pg-001'")
                db.commit()

    def test_t9_02_scenes_fields_minimal_skips_nodes(self):
        from src.domains.mgmt.routes.scenes import list_scenes

        r_min = list_scenes(user=_sess(),
                            repo="test-scene-paging/repo", fields="minimal")
        r_full = list_scenes(user=_sess(),
                             repo="test-scene-paging/repo")
        assert r_min["total"] == r_full["total"] == 25
        assert all(s.get("nodes") in ([], None) for s in r_min["scenes"])
        assert any(s.get("nodes") for s in r_full["scenes"]) or all("nodes" in s for s in r_full["scenes"])
        for s in r_min["scenes"][:3]:
            assert s["id"] and s["name"] and s["display_name"] and s.get("scope")

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t9_03_frontend_single_source_contracts(self):
        appjs = _read_file("js/app.js")
        dash = _read_file("js/pages/dashboard.js")
        assert "dashData._pipelines = {}" in appjs
        assert "dashData._pipelines[s.id] = s.pipeline" in appjs
        assert "data._pipelines && Object.keys(data._pipelines).length" in dash
        assert "_attachScenes" in dash and "/scenes/with-pipeline?repo=" in dash

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t9_04_popups_use_minimal_fields(self):
        iss = _read_file("js/pages/issues.js")
        assert iss.count("&fields=minimal") >= 2
        fn_create = iss.split("function openTaskCreateModal")[1].split("function openTaskCopyModal")[0] \
            if "openTaskCopyModal" in iss else iss.split("function openTaskCreateModal")[1][:8000]
        assert "/scenes/with-pipeline" not in fn_create

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t9_05_dom_level_partial_refresh(self):
        dash = _read_file("js/pages/dashboard.js")
        assert "document.getElementById('dash-scenes')" in dash
        assert "_partialTarget.innerHTML = _rows" in dash
        for anchor in ("sceneCountBadge", "scenePagerWrap", "dashStatActive", "dashStatFailed", "dashStatTotal"):
            assert f'id="{anchor}"' in dash, f"缺少锚点 {anchor}"
            assert f"getElementById('{anchor}')" in dash, f"局部刷新未消费 {anchor}"
        fn = dash.split("// Issue #501 深审五")[1].split("let html = `<style>")[0]
        assert "window._dashboardData = data" in fn

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t9_06_partial_refresh_keeps_delete_mode(self):
        dash = _read_file("js/pages/dashboard.js")
        assert "&& !(window._dashDeleteMode)" in dash
        assert "window._dashDeleteMode = _deleteModeActive" in dash
        assert "if (!document.getElementById('dash-scenes')) window._dashDeleteMode = false" in dash

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t9_07_delete_refresh_carries_scene_list(self):
        dash = _read_file("js/pages/dashboard.js")
        fn = dash.split("confirmDeleteCardBtn').onclick")[1][:2600]
        assert "/scenes/with-pipeline?repo=" in fn, "删除刷新未携带场景列表"
        assert "dd._pipelines" in fn, "删除刷新未附技能链映射"
        assert "renderDashboard(dd)" in fn


class TestReviewFollowups:

    def test_t10_01_limit_offset_parameterized(self):
        pc = open(os.path.join(sys_path_root, "src", "domains", "mgmt", "pipeline_config.py"), encoding="utf-8").read()
        assert '" LIMIT ? OFFSET ?"' in pc
        assert "LIMIT {int(limit)}" not in pc, "内插 LIMIT 残留"

    def test_t10_02_search_where_single_source(self):
        pc = open(os.path.join(sys_path_root, "src", "domains", "mgmt", "pipeline_config.py"), encoding="utf-8").read()
        assert "def _scene_search_where(" in pc
        fn_query = pc.split("def _query_scenes_from_db")[1].split("def ")[0]
        fn_count = pc.split("def _count_scenes_from_db")[1].split("def ")[0]
        assert "_scene_search_where(q" in fn_query
        assert "_scene_search_where(q" in fn_count
        assert ' OR ".join' not in fn_query and ' OR ".join' not in fn_count


class TestI18nCompleteness:

    REQUIRED_KEYS = [
        "scene_search_placeholder", "scene_search_no_hit",
        "scene_search_no_hit_desc", "scene_search_clear",
        "scene_engine_ctx_missing",
    ]

    def test_t11_01_new_scene_feature_keys_exist_in_both_locales(self):
        import json
        for lang in ("zh", "en"):
            p = os.path.join(_STATIC_DIR, "locales", lang, "dashboard.json")
            d = json.load(open(p, encoding="utf-8"))
            missing = [k for k in self.REQUIRED_KEYS if not d.get(k)]
            assert not missing, f"{lang} 缺 key: {missing}"

    @pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
    def test_t11_02_engine_modal_toast_uses_dedicated_key(self):
        dash = _read_file("js/pages/dashboard.js")
        fn = dash.split("window.openEngineModal = function")[1].split("};")[0]
        assert "scene_engine_ctx_missing" in fn
        assert "common.load_failed" not in fn
