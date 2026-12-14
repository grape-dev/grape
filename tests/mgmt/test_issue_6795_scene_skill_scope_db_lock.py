# -*- coding: utf-8 -*-
"""Issue #6795：db_lock 超时类瞬时异常不再被 scene_skill_scope 误判为 scope 冲突。

覆盖：
  T1 判官 ``evaluate``：瞬时锁异常默认仍 fail-closed（deny）；显式
     ``on_transient="allow"`` 时仅对瞬时锁异常放行（source=db_error）；
     非瞬时异常传 ``on_transient="allow"`` 仍 deny（降级通道只留给锁超时）。
  T2 派发入口 ``scene_targets._node_scope_check``：锁超时 → resolvable=True
     （降级放行）；非瞬时异常 → resolvable=False；真实 user 技能 scope
     冲突 → resolvable=False（fail-closed 不放松）。
  T3 ``resolve_scene_targets``：锁超时下 valid_targets 不塌缩；非瞬时
     异常下仍按 skill_unresolvable 归因。
  T4 指标：``grape_scene_skill_scope_db_error_total{policy}`` deny/allow
     均可计数并从 registry 读回。
"""
import os
import sqlite3
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.kernel.session_manager import db, db_lock  # noqa: E402
from src.kernel.db_lock_metrics import LockAcquireTimeout  # noqa: E402


def _unique():
    return uuid.uuid4().hex[:10]


def _repo_key():
    return f"gitcode:o6795-{_unique()}/r-{_unique()}"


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


def _lock_timeout():
    return LockAcquireTimeout(30.0, 30.0, "bg:sweeper", "fg:webhook")


class TestEvaluateTransient:
    """T1：判官的瞬时异常分类与显式降级通道。"""

    def test_transient_default_still_deny(self, monkeypatch):
        from src.api.scene_skill_scope import evaluate, is_transient_db_error
        import src.domains.mgmt.user.db as udb

        assert is_transient_db_error(_lock_timeout()) is True

        def _boom(*a, **kw):
            raise _lock_timeout()

        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        ev = evaluate({"skill": "any-skill"}, _repo_key(), "repo")
        assert ev["ok"] is False
        assert ev["source"] == "db_error"
        assert "fail-closed" in ev["reason"]

    def test_transient_on_transient_allow_degrades(self, monkeypatch):
        from src.api.scene_skill_scope import evaluate
        import src.domains.mgmt.user.db as udb

        def _boom(*a, **kw):
            raise _lock_timeout()

        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        ev = evaluate({"skill": "any-skill"}, _repo_key(), "repo",
                      on_transient="allow")
        assert ev["ok"] is True
        assert ev["source"] == "db_error"
        assert "降级放行" in ev["reason"]

    def test_non_transient_on_transient_allow_still_deny(self, monkeypatch):
        from src.api.scene_skill_scope import evaluate, is_transient_db_error
        import src.domains.mgmt.user.db as udb

        def _boom(*a, **kw):
            raise RuntimeError("db corrupt")

        assert is_transient_db_error(RuntimeError("db corrupt")) is False
        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        ev = evaluate({"skill": "any-skill"}, _repo_key(), "repo",
                      on_transient="allow")
        assert ev["ok"] is False
        assert ev["source"] == "db_error"
        assert "fail-closed" in ev["reason"]

    def test_sqlite_busy_classified_transient(self):
        from src.api.scene_skill_scope import is_transient_db_error
        assert is_transient_db_error(
            sqlite3.OperationalError("database is locked")) is True
        assert is_transient_db_error(
            RuntimeError("db_lock acquire timed out after 30.00s")) is True


class TestDispatchEntry:
    """T2：派发入口 `_node_scope_check` 的锁超时降级与双 deny 分支。"""

    def test_lock_timeout_degrades_resolvable(self, monkeypatch):
        from src.api.scene_targets import _node_scope_check
        import src.domains.mgmt.user.db as udb

        def _boom(*a, **kw):
            raise _lock_timeout()

        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        out = _node_scope_check({"id": "issue", "tag": "issue",
                                 "skill": "any-skill"}, _repo_key())
        assert out["resolvable"] is True
        assert out["scope_check"]["source"] == "db_error"
        assert out["scope_check"]["ok"] is True

    def test_non_transient_keeps_deny(self, monkeypatch):
        from src.api.scene_targets import _node_scope_check
        import src.domains.mgmt.user.db as udb

        def _boom(*a, **kw):
            raise RuntimeError("db down")

        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        out = _node_scope_check({"id": "issue", "tag": "issue",
                                 "skill": "any-skill"}, _repo_key())
        assert out["resolvable"] is False
        assert out["scope_check"]["source"] == "db_error"

    def test_real_scope_mismatch_still_deny(self):
        from src.api.scene_targets import _node_scope_check
        s = f"usk6795_{_unique()}"
        try:
            _mk_skill("user", "987654", s)
            out = _node_scope_check(
                {"id": "issue", "tag": "issue", "skill": s}, _repo_key())
            assert out["resolvable"] is False
            assert out["scope_check"]["source"] == "name"
            assert "scope 不匹配" in out["scope_check"]["reason"]
        finally:
            _rm_skill(s)


class TestValidTargetsDuringDbJitter:
    """T3：锁超时下派发 valid_targets 不塌缩。"""

    def test_lock_timeout_valid_targets_kept(self, monkeypatch):
        from src.api.scene_targets import resolve_scene_targets
        import src.domains.mgmt.user.db as udb

        def _boom(*a, **kw):
            raise _lock_timeout()

        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        cfg = {"scene_id": "default", "nodes": [
            {"id": "issue", "tag": "issue", "skill": "any-skill",
             "enabled": True}]}
        res = resolve_scene_targets("default", repo_key=_repo_key(), cfg=cfg)
        assert res["valid_targets"] == ["issue"]
        assert res["available_nodes"]
        assert res["target_reasons"] == {}

    def test_non_transient_collapses_with_reason(self, monkeypatch):
        from src.api.scene_targets import resolve_scene_targets, \
            REASON_SKILL_UNRESOLVABLE
        import src.domains.mgmt.user.db as udb

        def _boom(*a, **kw):
            raise RuntimeError("db down")

        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        cfg = {"scene_id": "default", "nodes": [
            {"id": "issue", "tag": "issue", "skill": "any-skill",
             "enabled": True}]}
        res = resolve_scene_targets("default", repo_key=_repo_key(), cfg=cfg)
        assert res["valid_targets"] == []
        assert res["target_reasons"]["issue"] == REASON_SKILL_UNRESOLVABLE


class TestDbErrorMetric:
    """T4：db_error 计数器按生效策略计数并可读回。"""

    def test_counter_records_deny_and_allow(self, monkeypatch):
        from prometheus_client import CollectorRegistry
        import src.kernel.scene_skill_scope_metrics as m
        from src.api.scene_skill_scope import evaluate
        import src.domains.mgmt.user.db as udb

        registry = CollectorRegistry()
        m.install(registry)

        def _boom(*a, **kw):
            raise _lock_timeout()

        monkeypatch.setattr(udb, "get_skill_scope_info", _boom)
        evaluate({"skill": "a"}, _repo_key(), "repo")
        evaluate({"skill": "b"}, _repo_key(), "repo", on_transient="allow")

        deny = registry.get_sample_value(
            "grape_scene_skill_scope_db_error_total_count", {"policy": "deny"})
        allow = registry.get_sample_value(
            "grape_scene_skill_scope_db_error_total_count", {"policy": "allow"})
        assert deny == 1.0
        assert allow == 1.0
