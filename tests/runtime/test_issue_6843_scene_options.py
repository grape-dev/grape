"""Issue #6843：issue 列表场景筛选选项按仓库关联场景全量去重返回。

验证点：
- 取值域与 issue 行分页解耦：仓库键候选集（跨平台/别名副本）下的场景全部返回；
- 同一 scene_id 在多个仓库键下的副本只保留一份（去重）；
- q 按展示名做子串过滤；
- 仓库 issue 列表响应携带 scene_options，且 scene_id 过滤压到 SQL WHERE。
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock

REPO_KEY = "gitcode:org/issue6843full"
ALIAS_KEY = "github:org/issue6843full"


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key IN (?, ?)",
                  (REPO_KEY, ALIAS_KEY))
        db.commit()


def _seed():
    _clean()
    with db_lock:
        c = db.cursor()
        for i in range(23):
            c.execute(
                "INSERT INTO devops_pipeline_scene"
                " (scene_id, name, display_name, repo_key, description, nodes_json, is_active)"
                " VALUES (?, ?, ?, ?, ?, '[]', 1)",
                (f"opt-{i:02d}", f"name-{i:02d}",
                 "A 展示场景 22" if i == 22 else f"展示场景 {i:02d}",
                 REPO_KEY, f"desc-{i:02d}"))
        # 别名键下的重复副本：相同 scene_id 不得二次进入下拉
        c.execute(
            "INSERT INTO devops_pipeline_scene"
            " (scene_id, name, display_name, repo_key, description, nodes_json, is_active)"
            " VALUES (?, ?, ?, ?, ?, '[]', 1)",
            ("opt-00", "name-00", "展示场景 00", ALIAS_KEY, "desc-00"))
        db.commit()


def setup_function():
    _seed()


def teardown_function():
    _clean()


def test_full_options_are_not_truncated_and_deduped():
    from src.domains.mgmt.pipeline_config import get_scene_options_for_repos

    options = get_scene_options_for_repos([REPO_KEY, ALIAS_KEY])
    ids = [o["id"] for o in options]
    assert len(ids) == 23, "下拉必须拿到全部场景，不受分页窗口影响"
    assert len(ids) == len(set(ids)), "跨仓库键同 scene_id 的副本必须去重"
    names = {o["id"]: o["name"] for o in options}
    assert ids == sorted(ids, key=lambda i: (names[i].lower(), i)), "按 (展示名, scene_id) 稳定输出"
    assert ids[0] == "opt-22", "排序以展示名为先，而非 scene_id"


def test_q_filters_by_display_name():
    from src.domains.mgmt.pipeline_config import get_scene_options_for_repos

    options = get_scene_options_for_repos([REPO_KEY], q="展示场景 1")
    assert [o["id"] for o in options] == [f"opt-{i:02d}" for i in range(10, 20)]


def test_empty_repo_keys_returns_empty():
    from src.domains.mgmt.pipeline_config import get_scene_options_for_repos

    assert get_scene_options_for_repos([]) == []


def test_scene_options_endpoint_returns_full_set(monkeypatch):
    import src.domains.runtime.routes.issues as ri

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO_KEY, ALIAS_KEY])
    out = ri.list_repo_scene_options("org", "issue6843full", q="",
                                     user={"id": 1, "org_id": 0, "auth_type": "takeover",
                                           "repo_key": REPO_KEY})
    assert out["total"] == 23
    assert len(out["scene_options"]) == 23
    assert {o["id"] for o in out["scene_options"]} >= {"opt-00", "opt-22"}


def test_repo_list_carries_scene_options_and_filters_by_scene(monkeypatch):
    import src.domains.runtime.issues_center as ic
    import src.domains.runtime.issues_center as ic
    import src.domains.mgmt.user.org_db as orgdb
    import src.domains.runtime.routes.issues as ri

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO_KEY])
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(orgdb, "is_org_personal", lambda org_id: True)

    captured = {}

    def _fake_query(where, params, order_by, include_user_id=False, limit=None, offset=None):
        captured["where"] = where
        captured["params"] = list(params)
        return []

    monkeypatch.setattr(ic, "_query_tasks", _fake_query)
    monkeypatch.setattr(ri, "_count_issues", lambda where, params, label="": 0)
    monkeypatch.setattr(ri, "_issue_attachments_batch", lambda repo_keys, *a, **k: {})
    monkeypatch.setattr(ri, "_query_pr_subscription_events", lambda repo_keys, *a, **k: [
        {"id": -901, "issue_number": 901, "title": "PR without scene", "status": "pending",
         "created_at": "2026-12-15T10:00:00+08:00", "scene_id": "", "is_pr_event": True},
        {"id": -902, "issue_number": 902, "title": "PR in scene", "status": "pending",
         "created_at": "2026-12-15T11:00:00+08:00", "scene_id": "opt-07", "is_pr_event": True},
    ])

    out = ri.list_repo_issues("org", "issue6843full", status="", sort_order="desc", mode="time",
                              assignees="", creators="", q="", statuses="",
                              scene_id="opt-07", page=1, per_page=20,
                              recent_terminal=0, include_deleted=0,
                              user={"id": 1, "org_id": 0})

    assert "scene_id=?" in captured["where"], "场景筛选必须压到 SQL，而不是只在已加载页本地过滤"
    assert "opt-07" in captured["params"]
    assert len(out["scene_options"]) == 23, "列表分页不应截断场景选项"
    assert out["total"] == 1, "场景筛选下 total 不应计入 scene_id 不匹配的 PR 伪卡片"
    assert [it.get("scene_id") for it in out["issues"] if it.get("is_pr_event")] == ["opt-07"]