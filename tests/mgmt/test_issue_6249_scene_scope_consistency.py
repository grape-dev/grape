# -*- coding: utf-8 -*-
"""Issue #6249：技能 scope 与场景 scope 不匹配的前置校验。

覆盖：
  R1 共享校验函数 ``scene_skill_scope.evaluate_scene_consistency`` 返回
     根因标记 scope_mismatch + 至少一条可执行修复路径；
  R2 场景保存/更新入口 ``_validate_scene_skill_scope`` 硬拒绝（400 结构化），
     可经 ``GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH=warn`` 降级为告警放行；
  R3 派发前置校验失败留痕带根因 scope_mismatch，可区分环境类失败；
  R4 scope 一致场景回归不受影响。
"""
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402


def _unique():
    return uuid.uuid4().hex[:10]


def _repo_key():
    return f"gitcode:o6249-{_unique()}/r-{_unique()}"


def _mk_skill(scope="user", owner="", sname="", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, "
            "skill_path, file_path, scope, owner_id, is_active) "
            "VALUES (?,?,?,?,?,?,?,?,1)",
            (sname, sname, "desc", agent_type, sname, "", scope, owner))
        db.commit()
        return c.lastrowid


def _rm_skill(sname):
    with db_lock:
        db.cursor().execute("DELETE FROM skill WHERE skill_name=?", (sname,))
        db.commit()


def _cleanup_events(repo_key):
    with db_lock:
        db.cursor().execute("DELETE FROM events WHERE repo_key=?", (repo_key,))
        db.commit()


def _mismatch_scope_info(repo_key, sname):
    from src.api.scene_skill_scope import evaluate
    return evaluate({"id": "issue", "tag": "issue", "skill": sname}, repo_key, "repo")


class TestSharedConsistency:
    """R1：共享校验函数的结构化产出。"""

    def test_mismatch_returns_root_cause_and_repair_paths(self):
        from src.api.scene_skill_scope import evaluate_scene_consistency
        repo = _repo_key()
        s = f"usk6249_{_unique()}"
        try:
            _mk_skill("user", "42", s)
            agg = evaluate_scene_consistency(
                [{"id": "issue", "tag": "issue", "skill": s}], repo, "repo")
            assert agg["ok"] is False
            assert agg["root_cause"] == "scope_mismatch"
            assert agg["repair_paths"], "必须给出至少一条可执行修复路径"
            v = agg["violations"][0]
            assert v["skill"] == s
            assert v["actual_scope"] == "user"
            assert v["expected_scope"] == "repo"
            assert v["root_cause"] == "scope_mismatch"
            assert v["repair_paths"]
        finally:
            _rm_skill(s)

    def test_consistent_scene_ok(self):
        from src.api.scene_skill_scope import evaluate_scene_consistency
        repo = _repo_key()
        s = f"rsk6249_{_unique()}"
        try:
            sid = _mk_skill("repo", repo, s)
            agg = evaluate_scene_consistency(
                [{"id": "issue", "tag": "issue", "skill": s, "skill_id": sid}],
                repo, "repo")
            assert agg["ok"] is True
            assert agg["root_cause"] == ""
            assert agg["repair_paths"] == []
        finally:
            _rm_skill(s)


class TestSaveEntry:
    """R2：保存/更新入口硬拒绝 + 可配置降级。"""

    def test_save_rejects_with_structured_scope_fields(self):
        from src.domains.mgmt.routes.scenes import _validate_scene_skill_scope
        repo = _repo_key()
        s = f"usk6249_{_unique()}"
        try:
            _mk_skill("user", "42", s)
            with pytest.raises(HTTPException) as ei:
                _validate_scene_skill_scope(
                    [{"id": "issue", "tag": "issue", "skill": s}],
                    repo, scene_id="sc-6249", operator_id="7")
            assert ei.value.status_code == 400
            detail = ei.value.detail
            assert detail["root_cause"] == "scope_mismatch"
            assert detail["repair_paths"], "400 必须透出至少一条修复路径"
            assert detail["violations"][0]["skill"] == s
            assert "scope 不匹配" in detail["message"]
        finally:
            _rm_skill(s)

    def test_save_degrades_to_warning_when_configured(self, monkeypatch):
        from src.domains.mgmt.routes.scenes import _validate_scene_skill_scope
        repo = _repo_key()
        s = f"usk6249_{_unique()}"
        try:
            _mk_skill("user", "42", s)
            monkeypatch.setenv("GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH", "warn")
            # 不抛异常即降级放行
            _validate_scene_skill_scope(
                [{"id": "issue", "tag": "issue", "skill": s}],
                repo, scene_id="sc-6249", operator_id="7")
        finally:
            _rm_skill(s)


class TestDispatchTrace:
    """R3：派发 failed 留痕根因 scope_mismatch，与环境类失败区分。"""

    def test_dispatch_fail_marks_scope_mismatch(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _fail_skill_resolve_event)
        repo = _repo_key()
        s = f"usk6249_{_unique()}"
        try:
            _mk_skill("user", "42", s)
            ev = _mismatch_scope_info(repo, s)
            result = _fail_skill_resolve_event(
                repo, s, "scene-x", "issue", ev["reason"],
                issue_id="#6249", scope_info=ev)
            assert result["root_cause"] == "scope_mismatch"
            assert result["repair_paths"]
            seq = result["seq"]
            assert seq and seq > 0
            with db_lock:
                row = db.cursor().execute(
                    "SELECT payload, failure_info FROM events WHERE seq=?",
                    (seq,)).fetchone()
            payload = json.loads(row[0]) if row[0] else {}
            fi = json.loads(row[1]) if row[1] else {}
            assert payload.get("root_cause") == "scope_mismatch"
            assert payload.get("repair_paths")
            assert fi.get("failure_category") == "scope_mismatch"
        finally:
            _cleanup_events(repo)
            _rm_skill(s)

    def test_fail_event_persists_root_cause_category(self):
        from src.domains.runtime.event_store import append_event
        from src.domains.runtime.pipeline.event_pipeline import _fail_event
        repo = _repo_key()
        try:
            seq = append_event(
                repo_key=repo, event_type="a2a_event", title="t",
                issue_id="#6249", agent_type="issue", source="pipeline",
                status="running")
            assert seq > 0
            _fail_event(seq, "场景 scope 与技能 scope 不匹配", diag={
                "code": "skill_resolve_failed",
                "phase": "dispatch",
                "root_cause": "scope_mismatch"})
            with db_lock:
                row = db.cursor().execute(
                    "SELECT status, failure_info FROM events WHERE seq=?",
                    (seq,)).fetchone()
            assert row and row[0] == "failed"
            fi = json.loads(row[1]) if row[1] else {}
            assert fi.get("failure_category") == "scope_mismatch"
        finally:
            _cleanup_events(repo)

    def test_env_failure_not_tagged_scope_mismatch(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _fail_skill_resolve_event)
        repo = _repo_key()
        s = f"usk6249_{_unique()}"
        try:
            _cleanup_events(repo)
            result = _fail_skill_resolve_event(
                repo, s, "scene-x", "issue", "技能 scope 查询异常",
                issue_id="#6249", scope_info={"source": "db_error"})
            assert result["root_cause"] == "scope_lookup_error"
            assert result["root_cause"] != "scope_mismatch"
        finally:
            _cleanup_events(repo)


class TestA2A400:
    """R5：A2A 400 回执透出 root_cause + repair_paths（Issue #6249）。"""

    _SKILL = "usk6249_a2a"

    def _mismatch(self, node, repo_key, scene_scope="repo", **kwargs):
        return {
            "ok": False, "skill": node.get("skill") or self._SKILL, "skill_id": 0,
            "actual_scope": "user", "expected_scope": scene_scope or "repo",
            "source": "name", "reason": f"技能 '{self._SKILL}' scope 不匹配",
            "node_id": "coding", "node_tag": "coding", "owner_id": "42",
            "rebind_candidates": [],
        }

    def _patch(self, monkeypatch):
        from src.domains.runtime.routes import webhook
        from src.domains.runtime.a2a_repo_scope import RepoKeyResolution
        monkeypatch.setattr(
            webhook, "_resolve_a2a_repo_scope",
            lambda repository: RepoKeyResolution(
                repository="grape-dev/grape",
                candidates=("gitcode:grape-dev/grape",),
                repo_key="gitcode:grape-dev/grape", resolved=True,
                resolution_source="managed_repos"))
        monkeypatch.setattr(
            webhook, "_authorize_a2a",
            lambda request, repo_key: {"user_id": 1, "username": "u"})
        monkeypatch.setattr(webhook, "_a2a_repo_fallback_check", lambda repo_key, hint: "ok")
        monkeypatch.setattr(webhook, "_a2a_register_repo", lambda repo_key: None)
        monkeypatch.setattr(webhook, "_issue_exists_in_db", lambda repo_key, issue_number: True)
        monkeypatch.setattr(
            webhook, "_scene_node_check",
            lambda repo_key, issue_number, agent_name: {"in_scene": True})
        import src.api.session_store as session_store
        import src.domains.runtime.event_store as event_store
        monkeypatch.setattr(session_store, "is_agent_enabled", lambda repo_key, agent: True)
        monkeypatch.setattr(
            session_store, "get_issue_scene",
            lambda repo_key, issue_id: ("sc-6249", "7"))
        monkeypatch.setattr(event_store, "append_event", lambda **kwargs: 42)
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        monkeypatch.setattr(
            ep, "resolve_skill_from_pipeline",
            lambda *args, **kwargs: self._SKILL)
        monkeypatch.setattr(ep, "resolve_scene_node_skill_id", lambda *args, **kwargs: 0)
        import src.api.scene_skill_scope as sss
        monkeypatch.setattr(sss, "evaluate", self._mismatch)

    def test_a2a_400_exposes_root_cause_and_repair_paths(self, monkeypatch):
        import asyncio
        from src.domains.runtime.routes.webhook import A2AHandoffBody, a2a_endpoint
        self._patch(monkeypatch)
        body = A2AHandoffBody(agent="coding", payload={
            "repository": "grape-dev/grape", "issue_number": "6249",
            "account": "u", "context": "review"})
        out = asyncio.run(a2a_endpoint(None, body, None))
        assert out.status_code == 400, out.body
        content = json.loads(out.body)
        assert content["root_cause"] == "scope_mismatch"
        assert content["repair_paths"], "400 必须透出至少一条修复路径"
        assert content["skill_resolve_failed"] is True
