import json
import pytest

from src.kernel.session_manager import db, db_lock

RK = "gitcode:org/sceneenv"
UID = "5100"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (RK,))
        c.execute("DELETE FROM devops_pipeline_scene WHERE repo_key=?", (RK,))
        db.commit()


def _seed_repo(dev_scene=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, dev_scene) "
            "VALUES (?,?,?,?,?)",
            (RK, "org", "sceneenv", "sceneenv", dev_scene))
        db.commit()


def _seed_issue(issue_number, scene_id):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, scene_id) VALUES (?,?,?,?,?)",
            (0, "", RK, issue_number, scene_id))
        db.commit()


def _seed_member():
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", (RK, "org", "sceneenv", "sceneenv"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)", (UID, RK, "org", "sceneenv"))
        db.commit()


def _seed_scene(scene_id, advanced_options=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
            "VALUES (?,?,?,?,?,?)",
            (scene_id, "DevOps Scene", RK, "[]", 1, advanced_options or "{}"))
        db.commit()
    _seed_member()


def _inject(issue_id="5", agent_type="", scene_id_override=""):
    from src.domains.runtime.pipeline.event_pipeline import _inject_scene_env
    env_extra = {}
    if scene_id_override:
        _inject_scene_env(env_extra, RK, issue_id, agent_type,
                          scene_id_override=scene_id_override)
    else:
        _inject_scene_env(env_extra, RK, issue_id, agent_type)
    return env_extra


def test_injects_scene_id_and_custom_fields_from_issue_scene():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"work_branch": "main", "custom_fields": [{"name": "ENV", "value": "prod"}]}')
    env = _inject()
    assert env["GRAPE_SCENE_ID"] == "devops-scene"
    assert env["ENV"] == "prod"


def test_injects_custom_field_name_as_var_name_directly():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"custom_fields": [{"name": "MY_API_KEY", "value": "xxx"}]}')
    env = _inject()
    assert env["MY_API_KEY"] == "xxx"
    assert "GRAPE_CF_1" not in env
    assert "GRAPE_CF_MAP" not in env


def test_custom_field_conflict_with_reserved_skipped():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"custom_fields": [{"name": "PATH", "value": "x"}, {"name": "GRAPE_XXX", "value": "y"}, {"name": "GOOD_KEY", "value": "z"}]}')
    env = _inject()
    assert "PATH" not in env
    assert "GRAPE_XXX" not in env
    assert env["GOOD_KEY"] == "z"


def test_custom_field_lowercase_skipped_at_runtime():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"custom_fields": [{"name": "my_key", "value": "x"}]}')
    env = _inject()
    assert "my_key" not in env


def test_secret_masked_from_get_but_injected():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"custom_fields": [{"name": "DEPLOY_SECRET", "value": "ultra-secret", "is_secret": true}]}')
    env = _inject()
    assert env["DEPLOY_SECRET"] == "ultra-secret"

    from src.kernel.scene_custom_env import normalize_custom_field
    f = normalize_custom_field({"name": "DEPLOY_SECRET", "value": "ultra-secret", "is_secret": True})
    assert f["is_secret"] is True
    f2 = normalize_custom_field({"name": "DEPLOY_URL", "value": "http://x"})
    assert f2["is_secret"] is False
    f3 = normalize_custom_field({"name": "MY_API_KEY", "value": "k"})
    assert f3["is_secret"] is True


def test_save_advanced_options_validates_uppercase_and_reserved():
    from fastapi import HTTPException
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{}')

    def _save(fields):
        return save_advanced_options("devops-scene",
                                     _Body(work_branch="main", custom_fields=fields),
                                     user={"id": UID}, repo="org/sceneenv")

    class _Body:
        def __init__(self, work_branch="", custom_fields=None):
            self.work_branch = work_branch
            self.custom_fields = custom_fields or []
            self.a2a_tail_template = None
            self.evaluation_type = None

    try:
        _save([{"name": "bad_key", "value": "1"}])
        assert False, "lowercase name should be rejected"
    except HTTPException as e:
        assert e.status_code == 400
    try:
        _save([{"name": "PATH", "value": "1"}])
        assert False, "reserved name should be rejected"
    except HTTPException as e:
        assert e.status_code == 400
    _save([{"name": "GOOD_KEY", "value": "1", "is_secret": True}])
    d = get_advanced_options("devops-scene", user={"id": UID}, repo="org/sceneenv")
    assert d["custom_fields"][0]["name"] == "GOOD_KEY"
    assert d["custom_fields"][0]["is_secret"] is True
    assert d["custom_fields"][0]["value"] == ""
    assert d["custom_fields"][0]["has_value"] is True


def test_secret_blank_value_preserves_old_value():
    from fastapi import HTTPException
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{}')

    class _Body:
        def __init__(self, work_branch="", custom_fields=None):
            self.work_branch = work_branch
            self.custom_fields = custom_fields or []
            self.a2a_tail_template = None
            self.evaluation_type = None

    save_advanced_options("devops-scene",
                          _Body(work_branch="main", custom_fields=[{"name": "DEPLOY_SECRET", "value": "orig", "is_secret": True}]),
                          user={"id": UID}, repo="org/sceneenv")
    save_advanced_options("devops-scene",
                          _Body(work_branch="main", custom_fields=[{"name": "DEPLOY_SECRET", "value": "", "is_secret": True}]),
                          user={"id": UID}, repo="org/sceneenv")
    d = get_advanced_options("devops-scene", user={"id": UID}, repo="org/sceneenv")
    assert d["custom_fields"][0]["name"] == "DEPLOY_SECRET"
    assert d["custom_fields"][0]["value"] == ""
    assert d["custom_fields"][0]["has_value"] is True


def test_unchecking_secret_keeps_value_and_returns_plaintext():
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{}')

    class _Body:
        def __init__(self, work_branch="", custom_fields=None):
            self.work_branch = work_branch
            self.custom_fields = custom_fields or []
            self.a2a_tail_template = None
            self.evaluation_type = None

    save_advanced_options("devops-scene",
                          _Body(work_branch="main", custom_fields=[{"name": "MY_KEY", "value": "real-value", "is_secret": True}]),
                          user={"id": UID}, repo="org/sceneenv")
    save_advanced_options("devops-scene",
                          _Body(work_branch="main", custom_fields=[{"name": "MY_KEY", "value": "real-value", "is_secret": False}]),
                          user={"id": UID}, repo="org/sceneenv")
    d = get_advanced_options("devops-scene", user={"id": UID}, repo="org/sceneenv")
    item = d["custom_fields"][0]
    assert item["name"] == "MY_KEY"
    assert item["is_secret"] is False
    assert item["value"] == "real-value"


def test_secret_suffix_name_explicit_false_stays_plain():
    from src.kernel.scene_custom_env import normalize_custom_field
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{}')

    class _Body:
        def __init__(self, work_branch="", custom_fields=None):
            self.work_branch = work_branch
            self.custom_fields = custom_fields or []
            self.a2a_tail_template = None
            self.evaluation_type = None

    f = normalize_custom_field({"name": "AUTH_KEY", "value": "v", "is_secret": False})
    assert f["is_secret"] is False

    save_advanced_options("devops-scene",
                          _Body(work_branch="main", custom_fields=[
                              {"name": "AUTH_KEY", "value": "v", "is_secret": False},
                              {"name": "MY_TOKEN", "value": "t"}]),
                          user={"id": UID}, repo="org/sceneenv")
    d = get_advanced_options("devops-scene", user={"id": UID}, repo="org/sceneenv")
    by_name = {x["name"]: x for x in d["custom_fields"]}
    assert by_name["AUTH_KEY"]["is_secret"] is False
    assert by_name["MY_TOKEN"]["is_secret"] is True


def test_fallback_to_repo_dev_scene():
    _seed_repo("repo-scene")
    _seed_scene("repo-scene", '{"custom_fields": []}')
    env = _inject()
    assert env["GRAPE_SCENE_ID"] == "repo-scene"
    assert "ENV" not in env


def test_empty_when_no_scene():
    env = _inject()
    assert "GRAPE_SCENE_ID" in env
    assert env["GRAPE_SCENE_ID"] == ""


def test_scene_with_work_branch_only_sets_scene_id():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"work_branch": "main"}')
    env = _inject()
    assert env["GRAPE_SCENE_ID"] == "devops-scene"
    assert "MY_API_KEY" not in env
    assert "GRAPE_CF_MAP" not in env


def test_resolve_scene_id_helper():
    from src.domains.runtime.pipeline.event_pipeline import _resolve_scene_id
    assert _resolve_scene_id(RK, "5") == ""
    _seed_issue(5, "devops-scene")
    assert _resolve_scene_id(RK, "#5") == "devops-scene"
    assert _resolve_scene_id(RK, "") == ""


def test_scope_single_agent_filtered():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"custom_fields": [{"name": "HUAWEI_AK", "value": "ak", "scope": ["sre"]}]}')
    env_coding = _inject(agent_type="coding")
    assert "HUAWEI_AK" not in env_coding
    env_sre = _inject(agent_type="sre")
    assert env_sre["HUAWEI_AK"] == "ak"


def test_scope_multi_agent_injected_to_any():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"custom_fields": [{"name": "CICD_ENV", "value": "x", "scope": ["coding", "qa"]}]}')
    assert _inject(agent_type="coding")["CICD_ENV"] == "x"
    assert _inject(agent_type="qa")["CICD_ENV"] == "x"
    assert "CICD_ENV" not in _inject(agent_type="sre")


def test_scope_all_default_and_missing_injects_everywhere():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{"custom_fields": [{"name": "V", "value": "1", "scope": ["all"]}, {"name": "W", "value": "2"}]}')
    for at in ("vod", "issue", "coding", "qa", "sre"):
        env = _inject(agent_type=at)
        assert env["V"] == "1"
        assert env["W"] == "2"


def test_scope_empty_and_unspecified_normalize_to_all():
    from src.kernel.scene_custom_env import normalize_scope
    assert normalize_scope(None) == ["all"]
    assert normalize_scope([]) == ["all"]
    assert normalize_scope("sre") == ["sre"]
    assert normalize_scope("all") == ["all"]
    assert normalize_scope(["coding", "qa"]) == ["coding", "qa"]
    assert normalize_scope(["all", "sre"]) == ["all"]
    assert normalize_scope(["coding", "bad"]) == ["coding"]


def test_scope_invalid_all_400():
    from fastapi import HTTPException
    from src.domains.mgmt.routes.scenes import save_advanced_options
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{}')

    class _Body:
        def __init__(self, work_branch="", custom_fields=None):
            self.work_branch = work_branch
            self.custom_fields = custom_fields or []
            self.a2a_tail_template = None
            self.evaluation_type = None

    try:
        save_advanced_options("devops-scene",
                              _Body(work_branch="main", custom_fields=[{"name": "X", "value": "1", "scope": ["hacker"]}]),
                              user={"id": UID}, repo="org/sceneenv")
        assert False, "invalid scope should be rejected"
    except HTTPException as e:
        assert e.status_code == 400


def test_scope_persisted_through_get_for_refill():
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", '{}')

    class _Body:
        def __init__(self, work_branch="", custom_fields=None):
            self.work_branch = work_branch
            self.custom_fields = custom_fields or []
            self.a2a_tail_template = None
            self.evaluation_type = None

    save_advanced_options("devops-scene",
                          _Body(work_branch="main", custom_fields=[
                              {"name": "HUAWEI_AK", "value": "ak", "is_secret": True, "scope": ["sre"]},
                              {"name": "CICD_ENV", "value": "v", "scope": ["coding", "qa"]},
                          ]),
                          user={"id": UID}, repo="org/sceneenv")
    d = get_advanced_options("devops-scene", user={"id": UID}, repo="org/sceneenv")
    by_name = {x["name"]: x for x in d["custom_fields"]}
    assert by_name["HUAWEI_AK"]["scope"] == ["sre"]
    assert by_name["CICD_ENV"]["scope"] == ["coding", "qa"]



_SUB_SCENE = "sub-scene-427"
_PR_NUM = "88"


def _seed_427():
    _seed_issue(419, "issue-scene")
    _seed_scene("issue-scene", '{"work_branch": "main", "custom_fields": []}')
    _seed_scene(_SUB_SCENE, json.dumps({
        "work_branch": "功能分支",
        "custom_fields": [
            {"name": "BUILD0007_PASSWORD", "value": "pw-427"},
            {"name": "TEST_INTERNAL_IP", "value": "192.0.2.59"},
        ],
    }))


def test_427_pr_linked_issue_scene_override_injects_subscription_custom_fields():
    _seed_427()
    env_before = _inject(issue_id="#419", agent_type="qa")
    assert env_before["GRAPE_SCENE_ID"] == "issue-scene"
    assert "BUILD0007_PASSWORD" not in env_before
    env = _inject(issue_id="#419", agent_type="qa", scene_id_override=_SUB_SCENE)
    assert env["GRAPE_SCENE_ID"] == _SUB_SCENE
    assert env["BUILD0007_PASSWORD"] == "pw-427"
    assert env["TEST_INTERNAL_IP"] == "192.0.2.59"


def test_427_pr_no_issue_pseudo_id_override_matches_regex_resolution():
    _seed_427()
    _pseudo_id = f"#pr_{_PR_NUM}_{_SUB_SCENE}"
    env_regex = _inject(issue_id=_pseudo_id, agent_type="qa")
    assert env_regex["GRAPE_SCENE_ID"] == _SUB_SCENE
    assert env_regex["BUILD0007_PASSWORD"] == "pw-427"
    env_override = _inject(issue_id=_pseudo_id, agent_type="qa", scene_id_override=_SUB_SCENE)
    assert env_override["GRAPE_SCENE_ID"] == _SUB_SCENE
    assert env_override["BUILD0007_PASSWORD"] == "pw-427"
    assert env_override == env_regex


def test_427_plain_issue_task_no_override_unchanged():
    _seed_427()
    env_default = _inject(issue_id="#419", agent_type="qa")
    assert env_default["GRAPE_SCENE_ID"] == "issue-scene"
    env_blank = _inject(issue_id="#419", agent_type="qa", scene_id_override="")
    assert env_blank == env_default
    assert "BUILD0007_PASSWORD" not in env_blank


def test_427_build_task_env_scene_override_redispatch_path():
    _seed_427()
    from src.domains.runtime.pipeline.event_pipeline import build_task_env

    env = build_task_env(RK, "qa", "#419", runtime_id=0, account="org/sceneenv",
                         issue_number="#419", scene_id_override=_SUB_SCENE)
    assert env["GRAPE_SCENE_ID"] == _SUB_SCENE
    assert env["BUILD0007_PASSWORD"] == "pw-427"
    assert env["TEST_INTERNAL_IP"] == "192.0.2.59"
    assert env["REPO_FULL_NAME"] == "org/sceneenv"
    assert env["REPO_OWNER"] == "org"
    assert env["REPO_NAME"] == "sceneenv"
    assert env["ISSUE_NUMBER"] == "419"

    env_no_override = build_task_env(RK, "qa", "#419", runtime_id=0,
                                     account="org/sceneenv", issue_number="#419")
    assert env_no_override["GRAPE_SCENE_ID"] == "issue-scene"
    assert "BUILD0007_PASSWORD" not in env_no_override


def test_427_redispatch_event_row_scene_id_passed_as_override():
    _seed_427()
    from src.domains.runtime.pipeline.event_pipeline import build_task_env

    evt_row = {
        "seq": 16189, "repo_key": RK, "issue_id": "#419", "agent_type": "qa",
        "event_type": "a2a_event", "title": "PR 订阅 QA", "status": "failed",
        "scene_id": _SUB_SCENE, "payload": "{}", "source": "a2a", "actor": "grape_bot",
    }
    _override = evt_row.get("scene_id") or ""
    assert _override == _SUB_SCENE
    env = build_task_env(RK, "qa", evt_row["issue_id"], runtime_id=0,
                         account="org/sceneenv", issue_number=evt_row["issue_id"],
                         scene_id_override=_override)
    assert env["GRAPE_SCENE_ID"] == _SUB_SCENE
    assert env["BUILD0007_PASSWORD"] == "pw-427"

    evt_plain = dict(evt_row, scene_id="issue-scene", event_type="issue_comment")
    env_plain = build_task_env(RK, "qa", evt_plain["issue_id"], runtime_id=0,
                               account="org/sceneenv", issue_number=evt_plain["issue_id"],
                               scene_id_override=evt_plain.get("scene_id") or "")
    assert env_plain["GRAPE_SCENE_ID"] == "issue-scene"
    assert "BUILD0007_PASSWORD" not in env_plain


def test_5221_bind_repo_companion_var_and_bindings_injected():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", json.dumps({"custom_fields": [
        {"name": "BLOG_HOST", "value": "http://blog", "bind_repo": "/Org/Fork/"},
    ]}))
    env = _inject()
    assert env["BLOG_HOST"] == "http://blog"
    assert env["BLOG_HOST_REPO"] == "Org/Fork"
    bindings = json.loads(env["GRAPE_SCENE_REPO_BINDINGS"])
    assert bindings["BLOG_HOST"]["repo"] == "Org/Fork"


def test_5221_bind_repo_mismatch_sets_flag():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", json.dumps({"custom_fields": [
        {"name": "BLOG_HOST", "value": "x", "bind_repo": "org/fork"},
    ]}))
    env = _inject()
    assert env["GRAPE_SCENE_REPO_BINDING_MISMATCH"] == "1"


def test_5221_bind_repo_match_no_mismatch_flag():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", json.dumps({"custom_fields": [
        {"name": "BLOG_HOST", "value": "x", "bind_repo": "Org/Sceneenv"},
    ]}))
    env = _inject()
    assert "GRAPE_SCENE_REPO_BINDING_MISMATCH" not in env


def test_5221_unbound_field_no_companion_no_bindings():
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", json.dumps({"custom_fields": [
        {"name": "ENV", "value": "prod"},
    ]}))
    env = _inject()
    assert env["ENV"] == "prod"
    assert "ENV_REPO" not in env
    assert "GRAPE_SCENE_REPO_BINDINGS" not in env


def test_5221_merge_linked_repo_tokens_merges_existing():
    from src.domains.runtime.pipeline.event_pipeline import _merge_linked_repo_tokens
    env = {"GRAPE_LINKED_REPO_TOKENS": json.dumps({"gitcode:o/a": "t1"})}
    _merge_linked_repo_tokens(env, {"gitcode:o/b": "t2"})
    assert json.loads(env["GRAPE_LINKED_REPO_TOKENS"]) == {
        "gitcode:o/a": "t1", "gitcode:o/b": "t2"}
    before = env["GRAPE_LINKED_REPO_TOKENS"]
    _merge_linked_repo_tokens(env, {})
    assert env["GRAPE_LINKED_REPO_TOKENS"] == before


def test_5221_preset_bind_repo_backfilled_on_update():
    from src.domains.mgmt.routes.scenes import save_advanced_options, get_advanced_options
    _seed_issue(5, "devops-scene")
    _seed_scene("devops-scene", json.dumps({
        "work_branch": "main",
        "preset_custom_fields": [
            {"name": "BLOG_HOST", "value": "orig", "bind_repo": "org/fork"},
        ],
        "custom_fields": [
            {"name": "BLOG_HOST", "value": "orig", "preset": True, "bind_repo": "org/fork"},
        ],
    }))

    class _Body:
        def __init__(self, work_branch="", custom_fields=None):
            self.work_branch = work_branch
            self.custom_fields = custom_fields or []
            self.a2a_tail_template = None
            self.evaluation_type = None

    save_advanced_options("devops-scene",
                          _Body(work_branch="main", custom_fields=[{"name": "BLOG_HOST", "value": "new"}]),
                          user={"id": UID}, repo="org/sceneenv")
    d = get_advanced_options("devops-scene", user={"id": UID}, repo="org/sceneenv")
    by_name = {x["name"]: x for x in d["custom_fields"]}
    assert by_name["BLOG_HOST"]["bind_repo"] == "org/fork"
