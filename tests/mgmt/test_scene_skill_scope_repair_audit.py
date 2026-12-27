import json
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.domains.mgmt.routes import scenes as scenes_mod



def _unique():
    return uuid.uuid4().hex[:10]


def _repo_key():
    return f"gitcode:o6499-{_unique()}/r-{_unique()}"


def _stub_db(monkeypatch, scene_id, nodes_json):
    import contextlib

    row = (scene_id, "test-scene", "Test Scene", nodes_json)

    class _FakeCursor:
        def execute(self, *a, **kw):
            pass

        def fetchall(self):
            return [row]

    class _FakeConn:
        def cursor(self):
            return _FakeCursor()

        def commit(self):
            pass

    fake_conn = _FakeConn()

    @contextlib.contextmanager
    def _fake_lock():
        yield

    monkeypatch.setattr("src.kernel.session_manager.db", fake_conn)
    monkeypatch.setattr("src.kernel.session_manager.db_lock", _fake_lock())



class TestSceneSkillScopeRepairAudit:

    def _setup(self, monkeypatch, repo_key, scene_id):
        monkeypatch.setattr(
            scenes_mod, "_resolve_scene_repo_key",
            lambda repo, user: repo_key)

        monkeypatch.setattr(
            "src.domains.mgmt.routes.skills._user_repo_keys",
            lambda user: [repo_key])

        violation = {"node_id": "issue", "node_tag": "issue",
                     "skill": "personal-skill", "actual_scope": "user",
                     "expected_scope": "repo"}
        monkeypatch.setattr(
            scenes_mod, "_collect_scene_skill_scope_violations",
            lambda nodes, rk, **kw: [violation])

        action = {"action": "unbind", "node_id": "issue",
                  "skill": "personal-skill"}
        repaired = [{"id": "issue", "tag": "issue", "skill": "",
                     "skill_pending": "personal-skill"}]
        monkeypatch.setattr(
            scenes_mod, "_repair_scene_skill_scope_nodes",
            lambda nodes, violations, mode, rd, user: (repaired, [action]))

        monkeypatch.setattr(
            "src.domains.mgmt.pipeline_config.update_custom_scene",
            lambda *a, **kw: None)

        nodes_json = json.dumps([{"id": "issue", "tag": "issue",
                                  "skill": "personal-skill"}])
        _stub_db(monkeypatch, scene_id, nodes_json)

    def test_dry_run_does_not_write_audit(self, monkeypatch):
        repo_key = _repo_key()
        scene_id = f"sc-dry-{_unique()}"
        self._setup(monkeypatch, repo_key, scene_id)

        audit_calls = []
        monkeypatch.setattr(
            "src.domains.mgmt.auth.audit.log_audit",
            lambda *a, **kw: audit_calls.append((a, kw)))

        user = {"id": 42, "username": "tester42"}
        result = scenes_mod.repair_scene_skill_scope(
            repo=repo_key, mode="unbind", dry_run=True, user=user)

        assert result["dry_run"] is True
        assert audit_calls == [], (
            "dry_run must not produce audit entry (no write occurred)")

    def test_actual_write_produces_audit_entry(self, monkeypatch):
        repo_key = _repo_key()
        scene_id = f"sc-write-{_unique()}"
        self._setup(monkeypatch, repo_key, scene_id)

        audit_calls = []
        monkeypatch.setattr(
            "src.domains.mgmt.auth.audit.log_audit",
            lambda *a, **kw: audit_calls.append((a, kw)))

        user = {"id": 42, "username": "tester42"}
        result = scenes_mod.repair_scene_skill_scope(
            repo=repo_key, mode="unbind", dry_run=False, user=user)

        assert result["dry_run"] is False
        assert result["repaired_scenes"] == 1
        assert len(audit_calls) == 1, (
            "actual write must produce exactly one audit entry")

        args, kwargs = audit_calls[0]
        event_type = args[0] if args else kwargs.get("event_type")
        assert event_type == "scene_skill_scope_repair", (
            f"audit event_type must be scene_skill_scope_repair, got {event_type}")

        detail = kwargs.get("detail") or {}
        assert detail.get("repo_key") == repo_key, (
            "audit detail must contain repo_key")
        assert detail.get("mode") == "unbind", (
            "audit detail must contain mode")
        assert detail.get("operator") == "tester42", (
            "audit detail must contain operator username")
        assert detail.get("repaired_scenes") == 1, (
            "audit detail must contain repaired_scenes count")
        assert isinstance(detail.get("actions_summary"), list), (
            "audit detail must contain actions_summary list")
        assert len(detail["actions_summary"]) == 1, (
            "actions_summary must have one entry per repaired scene")
        assert detail["actions_summary"][0]["scene_id"] == scene_id, (
            "actions_summary entry must reference the repaired scene_id")
        assert "unbind" in detail["actions_summary"][0]["actions"], (
            "actions_summary must list the unbind action")
