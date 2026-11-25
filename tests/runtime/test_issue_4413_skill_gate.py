# -*- coding: utf-8 -*-
"""Issue #4413 S4：技能门禁把「OBS 访问失败」与「缺包」分流。

验证点（`verify_skill_materializable`）：
  1. OBS 403(denied) → 阻断且文案含 `OBS access failed` / `obs_denied` / status/errorCode/requestId，
     **不含** `re-upload`（重传无效，禁止诱导人工做无效重传）；
  2. OBS 5xx/超时(upstream) → `obs_upstream`，同样不出 re-upload；
  3. OBS 404(missing) → 维持原「materialization source missing … re-upload」语义（缺包唯一来源）；
  4. 本地目录完整 + OBS 403 → 放行（存储故障不误伤有本地源的技能，保持既有行为）；
  5. 只有 `read_bytes` 的旧后端 → 按兼容路径判 missing（不误判为 denied）。
"""
import logging
import os
import shutil
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest  # noqa: E402

from src.domains.mgmt.user import db as user_db  # noqa: E402
from src.domains.runtime.engine.service import verify_skill_materializable  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402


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
    """按分类返回的存储后端（read_object 接口，与 ObsStorage 同形）。"""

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
    """统一 patch 存储入口：门禁内部 `from ...storage import get_skill_storage`。"""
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
        # 关键验收：不得再提示重传，也不得标成「源缺失」
        assert "re-upload" not in reason
        assert "materialization source missing" not in reason
        assert any(r.levelno == logging.WARNING and "obs_denied" in r.getMessage()
                   for r in caplog.records), "门禁必须留 WARNING（可告警/可检索）"

    def test_denied_with_complete_local_dir_passes(self, skill_row, patch_gate_storage):
        """存储故障 + 本地目录完整 → 放行（worker 可本地物化，不误伤）。"""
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
        """缺包判定只由 404 触发：文案保留 re-upload 指引（原语义不回归）。"""
        sname, sid = skill_row
        patch_gate_storage(FakeStorage("missing", None))
        ok, reason, _ = verify_skill_materializable(sname, skill_id=sid)
        assert not ok
        assert "materialization source missing" in reason
        assert "re-upload the skill package to fix" in reason
        assert "OBS access failed" not in reason

    def test_legacy_backend_without_read_object_treated_as_missing(self, skill_row, monkeypatch):
        """只有 read_bytes 的旧后端（返回 None）→ missing 分支，不得误判 denied。"""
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