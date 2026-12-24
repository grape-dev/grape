import logging
import os
import shutil
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest

from src.domains.mgmt.user import db as user_db
from src.domains.runtime.engine.service import verify_skill_materializable
from src.kernel.session_manager import db, db_lock


def _mk_skill_row(scope="user", owner="", sname="", file_path="", skill_path=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, skill_path, "
            "file_path, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,?,?,1)",
            (sname, sname, "desc", "vod", skill_path or sname, file_path, scope, owner))
        db.commit()
        return c.lastrowid


def _rm_row(sid):
    with db_lock:
        db.cursor().execute("DELETE FROM skill WHERE id=?", (sid,))
        db.commit()


class FakeStorage:

    backend_name = "fake"

    def __init__(self, kind, detail=None, data=None):
        self.kind = kind
        self.detail = detail
        self.data = data

    def read_object(self, key):
        return self.data, self.kind, self.detail

    def read_bytes(self, key):
        return self.data


@pytest.fixture
def skill_row():
    sname = f"gate4413_{uuid.uuid4().hex[:8]}"
    sid = _mk_skill_row(scope="user", owner="8", sname=sname,
                        file_path=f"skills/custom/8/{sname}/{sname}.zip")
    yield sname, sid
    _rm_row(sid)


@pytest.fixture
def patch_gate_storage(monkeypatch):
    def _apply(storage):
        import src.domains.runtime.storage as storage_mod
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: storage)

    return _apply


class TestDeniedBranch:
    def test_denied_reports_obs_failure_not_missing(self, skill_row, patch_gate_storage, caplog):
        sname, sid = skill_row
        patch_gate_storage(FakeStorage("denied", {"op": "get", "status": 403,
                                                  "kind": "denied",
                                                  "errorCode": "AccessDenied",
                                                  "requestId": "rid-gate-403"}))
        caplog.set_level(logging.WARNING, logger="devops-bot")
        ok, reason, got_sid = verify_skill_materializable(sname, skill_id=sid)
        assert not ok and got_sid == sid
        assert "OBS access failed" in reason
        assert "non-missing" in reason and "obs_denied" in reason
        assert "status=403" in reason and "errorCode=AccessDenied" in reason
        assert "requestId=rid-gate-403" in reason
        assert "re-upload" not in reason
        assert "materialization source missing" not in reason
        assert any(r.levelno == logging.WARNING and "obs_denied" in r.getMessage()
                   for r in caplog.records), "门禁必须留 WARNING（可告警/可检索）"

    def test_denied_with_complete_local_dir_passes(self, skill_row, patch_gate_storage):
        sname, sid = skill_row
        _dir = os.path.join(user_db.SKILL_DIR, "8", sname)
        os.makedirs(os.path.join(_dir, "references"), exist_ok=True)
        with open(os.path.join(_dir, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: %s\n---\nsee references/run.md\n" % sname)
        with open(os.path.join(_dir, "references", "run.md"), "w", encoding="utf-8") as f:
            f.write("# run")
        try:
            patch_gate_storage(FakeStorage("denied", {"status": 403, "kind": "denied",
                                                      "errorCode": "AccessDenied"}))
            ok, reason, _ = verify_skill_materializable(sname, skill_id=sid)
            assert ok, reason
            assert "local skill dir ok" in reason
        finally:
            shutil.rmtree(_dir, ignore_errors=True)


class TestUpstreamBranch:
    def test_upstream_reports_obs_upstream(self, skill_row, patch_gate_storage):
        sname, sid = skill_row
        patch_gate_storage(FakeStorage("upstream", {"op": "get", "status": 503,
                                                   "kind": "upstream",
                                                   "errorCode": "ServiceUnavailable",
                                                   "requestId": "rid-gate-503"}))
        ok, reason, _ = verify_skill_materializable(sname, skill_id=sid)
        assert not ok
        assert "OBS access failed" in reason and "obs_upstream" in reason
        assert "status=503" in reason
        assert "re-upload" not in reason


class TestMissingBranch:
    def test_404_keeps_missing_semantics(self, skill_row, patch_gate_storage):
        sname, sid = skill_row
        patch_gate_storage(FakeStorage("missing", None))
        ok, reason, _ = verify_skill_materializable(sname, skill_id=sid)
        assert not ok
        assert "materialization source missing" in reason
        assert "re-upload the skill package to fix" in reason
        assert "OBS access failed" not in reason

    def test_legacy_backend_without_read_object_treated_as_missing(self, skill_row, monkeypatch):
        sname, sid = skill_row

        class LegacyStorage:
            backend_name = "legacy"
            def read_bytes(self, key):
                return None

        import src.domains.runtime.storage as storage_mod
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: LegacyStorage())
        ok, reason, _ = verify_skill_materializable(sname, skill_id=sid)
        assert not ok
        assert "materialization source missing" in reason
        assert "OBS access failed" not in reason
