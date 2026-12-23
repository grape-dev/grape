"""Issue #5443 — 跨流水线移交默认指令按目标场景 issue 节点技能自适应。

覆盖：
- 映射单元：开发类保留「确认 Spec」、复盘类改为「复核既有产出」、无法判定走兜底。
- 需求中心 handoff_issue：目标场景 issue 节点技能决定 context 尾句。
- webhook _cross_pipeline_handoff 空 context 兜底：复盘类不再预设 Spec；开发类保留。
- 中英文 a2a_context 词条不再无条件断言「确认 Spec」。
"""
import asyncio
import json
import os
from unittest.mock import patch

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
# 复用 tests/conftest.py 的共享测试库，避免自建 DEVOPS_DB_PATH 与 per-test env 重置
# 形成 split-brain（session_manager.db 已绑一个库、断言读另一个库）。
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.domains.mgmt.pipeline_config import invalidate_scene_cache  # noqa: E402
from src.domains.runtime.routes import issues as issues_mod  # noqa: E402
from src.domains.runtime.routes import webhook as webhook_mod  # noqa: E402
from src.kernel.handoff_instruction import (
    classify_skill,
    issue_node_skill,
    resolve_issue_handoff_instruction,
)

init_database()

REPO = "gitcode:org/test-5443"


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "devops_pipeline_scene", "event_active_guard"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()
    invalidate_scene_cache()
    yield
    with db_lock:
        c = db.cursor()
        for _t in ("issue", "events", "devops_pipeline_scene", "event_active_guard"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()
    invalidate_scene_cache()


def _set_issue(number, scene_id="", assignee="", with_id=False):
    with db_lock:
        c = db.cursor()
        if with_id:
            c.execute(
                "INSERT INTO issue (id, user_id, assignee, repo_key, issue_number, title, "
                "status, scene_id) VALUES (?, 0, ?, ?, ?, ?, 'processing', ?)",
                (number, assignee, REPO, number, f"issue-{number}", scene_id))
        else:
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, status, scene_id) "
                "VALUES (0, ?, ?, ?, 'processing', ?)",
                (assignee, REPO, number, scene_id))
        db.commit()


def _set_scene(scene_id, nodes, advanced_options=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO devops_pipeline_scene "
            "(scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
            "VALUES (?,?,?,?,1,?)",
            (scene_id, scene_id, REPO, json.dumps(nodes),
             json.dumps(advanced_options or {})))
        db.commit()
    invalidate_scene_cache()


def _user():
    return {"id": 1, "username": "tester", "auth_type": "jwt"}


# ===== 映射单测 =====

def test_dev_skill_keeps_confirm_spec():
    out = resolve_issue_handoff_instruction(
        [{"id": "vod"}, {"id": "issue", "skill": "issue-cli"}])
    assert out["kind"] == "dev"
    assert out["mentions_spec"] is True
    assert "确认 Spec" in out["instruction"]


def test_dev_skill_prefix_variant():
    out = resolve_issue_handoff_instruction(
        [{"id": "issue", "skill": "issue-cli-1"}])
    assert out["kind"] == "dev"


@pytest.mark.parametrize(
    "skill",
    ["iac-issue", "skill-issue", "blog-issue", "org-intake-cli",
     "issue-advance", "issue"],
)
def test_existing_dev_skills_keep_confirm_spec(skill):
    """既有 dev 类 issue 节点技能（configs/pipelines.json）不得回退为兜底。"""
    out = resolve_issue_handoff_instruction([{"id": "issue", "skill": skill}])
    assert out["kind"] == "dev"
    assert out["mentions_spec"] is True
    assert "确认 Spec" in out["instruction"]


def test_review_skill_replaces_confirm_spec():
    out = resolve_issue_handoff_instruction(
        [{"id": "vod"}, {"id": "issue", "skill": "flywheel-review"}])
    assert out["kind"] == "review"
    assert out["mentions_spec"] is False
    assert "确认 Spec" not in out["instruction"]
    assert "复核确认既有产出/结论" in out["instruction"]


def test_unknown_skill_falls_back():
    out = resolve_issue_handoff_instruction([{"id": "vod"}, {"id": "issue"}])
    assert out["kind"] == "fallback"
    assert "按目标场景节点语义执行" in out["instruction"]
    assert "确认 Spec" not in out["instruction"]


def test_missing_issue_node_falls_back():
    out = resolve_issue_handoff_instruction([{"id": "vod"}, {"id": "coding"}])
    assert out["kind"] == "fallback"
    assert out["skill"] == ""
    assert "按目标场景节点语义执行" in out["instruction"]


def test_issue_node_skill_tag_fallback():
    assert issue_node_skill([{"id": "vod"}, {"tag": "issue", "skill": "flywheel-review"}]) \
        == "flywheel-review"


def test_issue_node_skill_id_empty_falls_back_to_tag():
    """id 节点 skill 为空时回退取 tag 节点 skill，而非直接走兜底。"""
    assert issue_node_skill([
        {"id": "issue", "skill": ""},
        {"tag": "issue", "skill": "iac-issue"},
    ]) == "iac-issue"


def test_classify_none_and_blank():
    assert classify_skill("") is None
    assert classify_skill(None) is None


def test_uncertain_skill_falls_back_not_confirm_spec():
    out = resolve_issue_handoff_instruction([{"id": "issue", "skill": "unknown-cli"}])
    assert out["kind"] == "fallback"
    assert "确认 Spec" not in out["instruction"]


# ===== 需求中心 handoff_issue 路径 =====

def _run_handoff(monkeypatch, issue_id, target_scene_id):
    captured = {}

    async def _fake_dispatch(agent, payload, user, force=False):
        captured["agent"] = agent
        captured["payload"] = payload
        return {"status": "ok", "seq": 1}

    monkeypatch.setattr(issues_mod, "_dispatch_a2a", _fake_dispatch)
    body = issues_mod.IssueHandoffBody(target_scene_id=target_scene_id)
    with patch("src.api.deps.user_db.get_managed_repos",
               return_value=[{"repo_key": REPO}]):
        res = asyncio.run(issues_mod.handoff_issue(issue_id, body, _user()))
    return res, captured


def test_handoff_issue_review_skill_context(monkeypatch):
    _set_issue(5443, "src-scene", with_id=True)
    _set_scene("src-scene", [{"id": "vod"}, {"id": "issue", "skill": "issue-cli"}])
    _set_scene("target-review", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "flywheel-review"},
    ])
    res, captured = _run_handoff(monkeypatch, 5443, "target-review")
    assert res.get("status") == "ok"
    ctx = captured["payload"]["context"]
    assert "确认 Spec" not in ctx
    assert "复核确认既有产出/结论" in ctx


def test_handoff_issue_dev_skill_context(monkeypatch):
    _set_issue(5444, "src-scene", with_id=True)
    _set_scene("src-scene", [{"id": "vod"}, {"id": "issue", "skill": "issue-cli"}])
    _set_scene("target-dev", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "issue-cli"},
    ])
    res, captured = _run_handoff(monkeypatch, 5444, "target-dev")
    assert res.get("status") == "ok"
    assert "确认 Spec" in captured["payload"]["context"]


# ===== webhook 空 context 兜底路径 =====

def _capture_handoff(monkeypatch, issue_number, scene_id, carried):
    calls = []

    def _fake_dispatch(repo_key, seq, agent_name, evt, **kwargs):
        calls.append(evt)
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE events SET runtime=? WHERE seq=?", ("engine-5443", seq))
            db.commit()
        return {"status": "ok", "seq": seq, "agent": agent_name}

    monkeypatch.setattr(webhook_mod, "run_a2a_dispatch", _fake_dispatch)
    result = webhook_mod._cross_pipeline_handoff(
        REPO, str(issue_number), scene_id, "vod",
        carried, "", None, "",
        "org/test-5443", "org/test-5443",
    )
    assert result["ok"] is True
    return calls


def test_webhook_empty_context_review_skill(monkeypatch):
    _set_issue(6001)
    _set_scene("target-review", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "flywheel-review"},
    ])
    calls = _capture_handoff(
        monkeypatch, 6001, "target-review",
        {"source_issue_number": 6001, "rating": "ready", "spec_ref": "spec-v9"})
    ctx = calls[0]["payload"]["context"]
    assert "确认 Spec" not in ctx
    assert "Spec 参考" not in ctx
    assert "复核确认既有产出/结论" in ctx


def test_webhook_empty_context_dev_skill(monkeypatch):
    _set_issue(6002)
    _set_scene("target-dev", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "issue-cli"},
    ])
    calls = _capture_handoff(
        monkeypatch, 6002, "target-dev",
        {"source_issue_number": 6002, "rating": "ready", "spec_ref": "spec-v9"})
    ctx = calls[0]["payload"]["context"]
    assert "确认 Spec" in ctx
    assert "Spec 参考: spec-v9" in ctx


def test_webhook_empty_context_unknown_skill_fallback(monkeypatch):
    _set_issue(6003)
    _set_scene("target-noissue", [{"id": "vod", "skill": "vod-skill"}])
    calls = _capture_handoff(
        monkeypatch, 6003, "target-noissue",
        {"source_issue_number": 6003, "rating": "ready", "spec_ref": "spec-v9"})
    ctx = calls[0]["payload"]["context"]
    assert "按目标场景节点语义执行" in ctx
    assert "确认 Spec" not in ctx
    assert "Spec 参考" not in ctx


def _clear_runtime_events():
    with db_lock:
        c = db.cursor()
        for _t in ("events", "event_active_guard"):
            c.execute(f"DELETE FROM {_t} WHERE repo_key=?", (REPO,))
        db.commit()


def test_reentry_reuses_adaptive_tail(monkeypatch):
    """续跑/重入：复用持久化 carried_context 重新生成 context 时继承新尾句。"""
    from src.api.session_store import get_carried_context

    _set_issue(6004)
    _set_scene("target-review", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "flywheel-review"},
    ])
    _capture_handoff(
        monkeypatch, 6004, "target-review",
        {"source_issue_number": 6004, "rating": "ready", "spec_ref": "spec-v9"})
    persisted = get_carried_context(REPO, 6004)
    assert persisted, "handoff 应持久化 carried_context 供续跑/重入继承"

    _clear_runtime_events()
    calls = _capture_handoff(monkeypatch, 6004, "target-review", persisted)
    ctx = calls[0]["payload"]["context"]
    assert "确认 Spec" not in ctx
    assert "复核确认既有产出/结论" in ctx


# ===== i18n 词条 =====

def test_i18n_a2a_context_not_unconditional_confirm_spec():
    zh = json.load(open(os.path.join(
        ROOT, "src/api/frontend/shell/locales/zh/issues.json"), encoding="utf-8"))
    en = json.load(open(os.path.join(
        ROOT, "src/api/frontend/shell/locales/en/issues.json"), encoding="utf-8"))
    zh_ctx = zh["cross_pipeline"]["a2a_context"]
    en_ctx = en["cross_pipeline"]["a2a_context"]
    assert "复盘" in zh_ctx and "确认 Spec" in zh_ctx
    assert "复核确认既有产出/结论" in zh_ctx
    assert "按目标场景节点语义执行" in zh_ctx
    assert "review" in en_ctx.lower() and "confirm Spec" in en_ctx
    assert "output/conclusion" in en_ctx
    assert "target scene node semantics" in en_ctx


# ===== Issue #7085：目标场景显式模板（默认 / 案例测评类）+ 幂等键剥离 =====

from src.kernel.a2a_context import a2a_context_key
from src.kernel.handoff_instruction import (
    CASE_EVAL_INSTRUCTION,
    instruction_templates,
    strip_instruction_tail,
)


def test_case_eval_template_from_scene_declaration():
    out = resolve_issue_handoff_instruction(
        [{"id": "issue", "skill": "issue-lite"}],
        {"a2a_tail_template": "case_eval"})
    assert out["kind"] == "case_eval"
    assert out["instruction"] == CASE_EVAL_INSTRUCTION
    assert out["mentions_spec"] is False


def test_case_eval_template_from_evaluation_type():
    out = resolve_issue_handoff_instruction(
        [{"id": "issue", "skill": "issue-cli"}],
        {"evaluation_type": "case_eval"})
    assert out["kind"] == "case_eval"
    assert out["instruction"] == CASE_EVAL_INSTRUCTION


def test_case_eval_declared_on_issue_node():
    out = resolve_issue_handoff_instruction(
        [{"id": "vod"}, {"id": "issue", "skill": "issue-cli",
                         "evaluation_type": "case_eval"}])
    assert out["kind"] == "case_eval"


def test_other_node_evaluation_type_ignored():
    """只有 issue 节点的评测声明决定尾句，coding 等节点不得改写。"""
    out = resolve_issue_handoff_instruction(
        [{"id": "coding", "skill": "coding-cli", "evaluation_type": "case_eval"},
         {"id": "issue", "skill": "issue-cli"}])
    assert out["kind"] == "dev"


def test_explicit_default_template_overrides_eval_type():
    out = resolve_issue_handoff_instruction(
        [{"id": "issue", "skill": "issue-cli"}],
        {"a2a_tail_template": "default", "evaluation_type": "case_eval"})
    assert out["kind"] == "dev"
    assert out["mentions_spec"] is True


def test_scene_default_override_beats_issue_node():
    """场景显式 default 优先于 issue 节点的案例测评声明。"""
    out = resolve_issue_handoff_instruction(
        [{"id": "issue", "skill": "issue-cli", "evaluation_type": "case_eval"}],
        {"a2a_tail_template": "default"})
    assert out["kind"] == "dev"


def test_undeclared_scene_keeps_default_template():
    out = resolve_issue_handoff_instruction(
        [{"id": "issue", "skill": "issue-cli"}], {})
    assert out["kind"] == "dev"
    assert "确认 Spec" in out["instruction"]


def test_context_key_stable_across_tail_templates():
    """同一业务正文换模板后去重键不变（模板段不参与摘要）。"""
    body = "用户在需求中心发起跨流水线移交（Issue #7001）：目标场景 target-review，"
    keys = {
        a2a_context_key("", body + template)
        for template in instruction_templates()
    }
    assert keys == {a2a_context_key("", body)}


def test_context_key_distinguishes_different_business_body():
    a = a2a_context_key("", "业务正文 A" + CASE_EVAL_INSTRUCTION)
    b = a2a_context_key("", "业务正文 B" + CASE_EVAL_INSTRUCTION)
    assert a != b


def test_strip_instruction_tail_removes_only_known_suffix():
    assert strip_instruction_tail("正文" + CASE_EVAL_INSTRUCTION) == "正文"
    assert strip_instruction_tail("正文无尾句") == "正文无尾句"


def test_handoff_issue_case_eval_scene_context(monkeypatch):
    _set_issue(7085, "src-scene", with_id=True)
    _set_scene("src-scene", [{"id": "vod"}, {"id": "issue", "skill": "issue-cli"}])
    _set_scene("target-case", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "issue-lite"},
    ], advanced_options={"a2a_tail_template": "case_eval"})
    res, captured = _run_handoff(monkeypatch, 7085, "target-case")
    assert res.get("status") == "ok"
    assert CASE_EVAL_INSTRUCTION in captured["payload"]["context"]
    assert "确认 Spec" not in captured["payload"]["context"]


def test_strip_instruction_tail_removes_dev_spec_reference():
    """开发类尾句前的 Spec 参考片段随尾句一起剥离（换模板后正文不残留该行）。"""
    body = "跨流水线接续：来源 Issue #7002，目标场景 target-x，评级 ready。"
    dev = body + "Spec 参考: spec-v9。" + "请快速复核后流转至 issue 确认 Spec。"
    assert strip_instruction_tail(dev) == body


def test_webhook_context_key_independent_of_target_template(monkeypatch):
    """同一 webhook 兜底正文在同一目标场景切换模板后去重键相等。

    开发类模板在尾句前插入「Spec 参考」，案例测评类不插入；若该片段留在业务正文，
    默认模板与案例测评模板会得到不同的 a2a_context_key（同源交办被去重键区分）。
    """
    _set_issue(7003)
    _set_scene("target-switch-7085", [
        {"id": "vod", "skill": "vod-skill"},
        {"id": "issue", "skill": "issue-cli"},
    ])
    carried = {"source_issue_number": 7003, "rating": "ready", "spec_ref": "spec-v9"}

    dev_ctx = _capture_handoff(
        monkeypatch, 7003, "target-switch-7085", carried)[0]["payload"]["context"]
    _clear_runtime_events()

    with db_lock:
        c = db.cursor()
        c.execute(
            "UPDATE devops_pipeline_scene SET advanced_options=? "
            "WHERE scene_id=? AND repo_key=?",
            (json.dumps({"a2a_tail_template": "case_eval"}),
             "target-switch-7085", REPO))
        db.commit()
    invalidate_scene_cache()
    case_ctx = _capture_handoff(
        monkeypatch, 7003, "target-switch-7085", carried)[0]["payload"]["context"]

    assert "Spec 参考: spec-v9" in dev_ctx
    assert "Spec 参考" not in case_ctx
    assert a2a_context_key("", dev_ctx) == a2a_context_key("", case_ctx)
