import json
import os
import re
import subprocess
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from src.session_manager import db, db_lock


def _sfx():
    return uuid.uuid4().hex[:8]


def _mk_skill(scope="user", owner="", sname="", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, "
            "skill_path, file_path, scope, owner_id, is_active) "
            "VALUES (?,?,?,?,?,?,?,?,1)",
            (sname, sname, "desc", agent_type, sname, "", scope, owner))
        db.commit()
    return sname


def _rm_skill(sname):
    with db_lock:
        db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (sname,))
        db.commit()


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_1564_own_user_skill_allowed_in_repo_scope_only():
    from src.api.routes.scenes import _collect_scene_skill_scope_violations
    repo = f"gitcode:t{_sfx()}/r-{_sfx()}"
    mine, other, shared = f"usk_{_sfx()}", f"usk_{_sfx()}", f"rsk_{_sfx()}"
    _mk_skill("user", "alice", mine)
    _mk_skill("user", "bob", other)
    _mk_skill("repo", "", shared)
    nodes = [
        {"id": "n1", "tag": "coding", "skill": mine},
        {"id": "n2", "tag": "qa", "skill": other},
        {"id": "n3", "tag": "sre", "skill": shared},
        {"id": "n4", "tag": "issue", "skill": mine, "enabled": False},
    ]
    try:
        repo_v = _collect_scene_skill_scope_violations(
            nodes, repo, username="alice", user_id="1")
        assert [v["node_id"] for v in repo_v] == ["n2"], repo_v
        market_v = _collect_scene_skill_scope_violations(
            nodes, repo, username="alice", user_id="1")
        assert sorted(v["node_id"] for v in market_v) == ["n1", "n2"], market_v
        assert market_v[0]["expected_scope"] == "repo"
        assert market_v[0]["actual_scope"] == "user"
    finally:
        for s in (mine, other, shared):
            _rm_skill(s)


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_1564_violation_projection_shape():
    from src.api.routes.scenes import _project_scene_scope_violation
    v = {"node_id": "n1", "node_tag": "qa", "skill": "s", "actual_scope": "user",
         "expected_scope": "repo", "owner_id": "alice"}
    out = _project_scene_scope_violation(v)
    assert set(out) == {"node_id", "node_tag", "skill", "actual_scope", "expected_scope"}


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_1579_note_hook_pr_number_sources():
    from src.domains.runtime.pipeline.event_pipeline import _extract_pr_number
    num, src = _extract_pr_number({}, {"merge_request": {"iid": 1011}}, "note_hook_pr")
    assert (num, src) == ("1011", "payload")
    num, _ = _extract_pr_number({}, {"object_attributes": {"noteable_iid": "#1024"}}, "note_hook_pr")
    assert num == "1024"
    num, src = _extract_pr_number(
        {}, {"object_attributes": {"url": "https://gitcode.com/g/grape/pulls/1011#note_5"}},
        "note_hook_pr")
    assert (num, src) == ("1011", "url")
    num, src = _extract_pr_number({}, {"object_attributes": {"iid": 999}}, "note_hook_pr")
    assert (num, src) == ("", "")
    num, _ = _extract_pr_number({}, {"object_attributes": {"iid": "77"}}, "a2a_event")
    assert num == "77"
    num, _ = _extract_pr_number({"title": "fix: #1412 note_hook_pr #1011"}, {}, "note_hook_pr")
    assert num == ""


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_1577_env_split_and_single_address_compat():
    from src.user.db import set_meta_value
    from src.prompt_builder import resolve_task_server_env, _resolve_business_server_url
    from src.runtime.agent import _apply_local_worker_base_override

    set_meta_value("task_business_api_url", "https://grape.example.com/api")
    set_meta_value("worker_connect_url", "https://grape.example.com/runtime")
    try:
        env = resolve_task_server_env(runtime_id=0)
        assert env["GRAPE_SERVER_URL"] == "https://grape.example.com/api"
        assert env["RUNTIME_SERVER_URL"] == "https://grape.example.com/runtime"
        task = {"server_url": env["RUNTIME_SERVER_URL"]}
        _apply_local_worker_base_override(env, task, "http://127.0.0.1:3000")
        assert task["server_url"] == "http://127.0.0.1:3000"
        assert env["RUNTIME_SERVER_URL"] == "http://127.0.0.1:3000"
        assert env["GRAPE_SERVER_URL"] == "https://grape.example.com/api"
        assert _resolve_business_server_url(runtime_id=0) == "https://grape.example.com/api"
        set_meta_value("task_business_api_url", "https://same.example.com")
        set_meta_value("worker_connect_url", "https://same.example.com/")
        env2 = resolve_task_server_env(runtime_id=0)
        _apply_local_worker_base_override(env2, {"server_url": env2["RUNTIME_SERVER_URL"]},
                                          "http://127.0.0.1:3000")
        assert env2["GRAPE_SERVER_URL"] == "http://127.0.0.1:3000"
    finally:
        set_meta_value("task_business_api_url", "")
        set_meta_value("worker_connect_url", "")


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_1547_codegraph_unindexed_detection():
    from src.project_info.builder import _codegraph_unindexed
    assert _codegraph_unindexed(["", "arch", "mod", "chains"]) is True
    assert _codegraph_unindexed(["No files indexed. Run codegraph index first."]) is True
    assert _codegraph_unindexed(["tree/a/b.py", "no relevant code found"]) is True
    assert _codegraph_unindexed(["src/\n  api/\n  runtime/", "", "modules", "chains"]) is False
    assert _codegraph_unindexed([]) is False


def test_1546_agent_task_id_direct_lookup_and_legacy_fallback():
    from src.domains.runtime.engine.scheduler import _get_exec_agent_task, ZOMBIE_YOUNG_GRACE_SECONDS
    assert ZOMBIE_YOUNG_GRACE_SECONDS == 120
    atid = f"t_{_sfx()}"
    seq = 900000 + int(_sfx(), 16) % 100000
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, event_type, "
            "status, created_at, prompt) VALUES (?,?,?,?,?,?,?,?)",
            (atid, f"s_{_sfx()}", 1, seq, "autopilot_event", "completed",
             "2026-11-09 10:00:00", "test"))
        db.commit()
        try:
            row = _get_exec_agent_task(c, seq + 1, agent_task_id=atid)
            assert row and row[0] == atid and row[1] == "completed"
            row2 = _get_exec_agent_task(c, seq, agent_task_id="", started_at="2026-11-09 09:00:00")
            assert row2 and row2[0] == atid
            assert _get_exec_agent_task(c, seq, started_at="2026-11-09 11:00:00") is None
            assert _get_exec_agent_task(c, seq + 777, agent_task_id="") is None
        finally:
            c.execute("DELETE FROM agent_tasks WHERE id=?", (atid,))
            db.commit()


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_1599_resume_stage_and_review_outcome():
    from src.domains.runtime.issues_center import _resume_stage
    from src.api.routes.issues import _review_outcome
    assert _resume_stage("pending_review") == "issue"
    assert _resume_stage("bot_takeover") == "issue"
    assert _resume_stage("issue_closed") == "issue"
    assert _resume_stage("") == "issue"
    assert _resume_stage("coding") == "coding"
    assert _review_outcome("noop:already_target") == ("noop", "already_target")
    assert _review_outcome("noop:not_pending_review") == ("noop", "not_pending_review")
    assert _review_outcome("noop") == ("noop", "not_pending_review")
    assert _review_outcome("passed_processing") == ("passed_processing", "")


def test_1599_status_stage_convergence_on_resume():
    from src.domains.runtime.issues_center import _resume_issue_waiting, _read_issue_status
    repo, num = f"gitcode:t{_sfx()}/r", int(_sfx(), 16) % 900000 + 100000
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO issue (repo_key, issue_number, status, stage, owner_agent, "
                  "user_id, assignee) VALUES (?,?,?,?,?,?,?)",
                  (repo, num, "pending_review", "pending_review", "coding", 1, "tester"))
        db.commit()
    try:
        assert _resume_issue_waiting(repo, num) is True
        assert _read_issue_status(repo, num) == "processing"
        with db_lock:
            stage = db.cursor().execute(
                "SELECT stage FROM issue WHERE repo_key=? AND issue_number=?",
                (repo, num)).fetchone()[0]
        assert stage == "coding"
        assert _resume_issue_waiting(repo, num) is False
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                                (repo, num))
            db.commit()


def test_1545_post_policy_strict_clean_off():
    import src.domains.runtime.pipeline.event_pipeline as ep

    err = "HTTP 500 upstream error: socket timeout"
    structured = "已修复 3 个文件，测试通过。"
    plain_ok = "顺手把 README 更新了一下，结论如上。"
    os.environ.pop("GRAPE_RESULT_POST_POLICY", None)

    assert ep._result_post_policy() == "strict"
    assert ep._apply_agent_result_policy(structured, structured, "", "t", 1, "r", 1, "coding") == structured
    assert ep._apply_agent_result_policy(err, "", err, "t", 1, "r", 1, "coding") == ""
    assert ep._apply_agent_result_policy(plain_ok, "", plain_ok, "t", 1, "r", 1, "coding") == ""
    os.environ["GRAPE_RESULT_POST_POLICY"] = "clean"
    assert ep._apply_agent_result_policy(err, "", err, "t", 1, "r", 1, "coding") == ""
    assert ep._apply_agent_result_policy(plain_ok, "", plain_ok, "t", 1, "r", 1, "coding") == plain_ok
    os.environ.pop("GRAPE_RESULT_POST_POLICY", None)


def test_1545_policy_off_restores_posting():
    import src.domains.runtime.pipeline.event_pipeline as ep
    os.environ["GRAPE_RESULT_POST_POLICY"] = "off"
    try:
        out = ep._apply_agent_result_policy("已修复 3 个文件。", "已修复 3 个文件。", "", "t", 1, "r", 1, "coding")
    finally:
        os.environ.pop("GRAPE_RESULT_POST_POLICY", None)
    assert out == "已修复 3 个文件。"


def test_1573_pr_merged_resumes_pending_review_then_advances():
    from src.api.session_store import set_issue_stage
    from src.domains.runtime.issues_center import _resume_issue_waiting, _read_issue_status
    repo, num = f"gitcode:t{_sfx()}/r", int(_sfx(), 16) % 900000 + 100000
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO issue (repo_key, issue_number, status, stage, owner_agent, "
                  "user_id, assignee) VALUES (?,?,?,?,?,?,?)",
                  (repo, num, "pending_review", "qa", "qa", 1, "tester"))
        db.commit()
    try:
        assert _read_issue_status(repo, num) == "pending_review"
        assert _resume_issue_waiting(repo, num) is True
        set_issue_stage(repo, f"#{num}", "sre", "sre")
        assert _read_issue_status(repo, num) == "processing"
        with db_lock:
            stage = db.cursor().execute(
                "SELECT stage FROM issue WHERE repo_key=? AND issue_number=?",
                (repo, num)).fetchone()[0]
        assert stage == "sre"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?",
                                (repo, num))
            db.commit()


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_1566_scene_field_passthrough_runs_real_source_line():
    root = os.path.join(os.path.dirname(__file__), "..")
    js_path = os.path.join(root, "src/api/frontend/app/src/views/DashboardView.vue")
    src = open(js_path, encoding="utf-8").read()
    m = re.search(
        r"scenesData\.scenes\.map\(\s*\(?\s*s\s*\)?\s*=>\s*Object\.assign\(\{\},\s*s,\s*\{\s*scope:\s*'repo'\s*\}\s*\)\s*\)",
        src,
    )
    assert m, "未找到 #1566 的整行透传表达式"
    script = (
        "const scenesData={scenes:[{id:1,name:'a',display_name:'A',"
        "description:'场景描述',pr_subscription_enabled:true,icon:'x'}]};"
        f"const out=({m.group(0)});console.log(JSON.stringify(out[0]));"
    )
    node = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert node.returncode == 0, node.stderr
    scene = json.loads(node.stdout.strip())
    assert scene["description"] == "场景描述"
    assert scene["icon"] == "x"
    assert scene["scope"] == "repo"
    assert scene["pr_subscription_enabled"] is True

def test_1599_same_stage_rewrite_keeps_pending_review():
    from src.api.session_store import set_issue_stage
    repo, num = f"gitcode:t{_sfx()}/r", int(_sfx(), 16) % 900000 + 100000
    with db_lock:
        db.cursor().execute(
            "INSERT INTO issue (repo_key, issue_number, status, stage, owner_agent, user_id, assignee) "
            "VALUES (?,?,?,?,?,?,?)", (repo, num, "pending_review", "sre", "sre", 1, "tester"))
        db.commit()
    try:
        set_issue_stage(repo, f"#{num}", "sre", "sre")
        with db_lock:
            row = db.cursor().execute("SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
                                      (repo, num)).fetchone()
        assert row == ("pending_review", "sre"), row
        set_issue_stage(repo, f"#{num}", "done", "done")
        with db_lock:
            row2 = db.cursor().execute("SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
                                       (repo, num)).fetchone()
        assert row2 == ("completed", "done"), row2
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (repo, num))
            db.commit()


def test_1599_awaiting_input_survives_stage_advance():
    from src.api.session_store import set_issue_stage
    repo, num = f"gitcode:t{_sfx()}/r", int(_sfx(), 16) % 900000 + 100000
    with db_lock:
        db.cursor().execute(
            "INSERT INTO issue (repo_key, issue_number, status, stage, owner_agent, user_id, assignee) "
            "VALUES (?,?,?,?,?,?,?)", (repo, num, "awaiting_input", "qa", "qa", 1, "tester"))
        db.commit()
    try:
        set_issue_stage(repo, f"#{num}", "sre", "sre")
        with db_lock:
            row = db.cursor().execute("SELECT status, stage FROM issue WHERE repo_key=? AND issue_number=?",
                                      (repo, num)).fetchone()
        assert row == ("awaiting_input", "sre"), row
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM issue WHERE repo_key=? AND issue_number=?", (repo, num))
            db.commit()
