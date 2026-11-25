# -*- coding: utf-8 -*-
"""Issue #4413 S5：技能上传/更新 502 兜底——ERROR 日志 + 脱敏可诊断 body。

验证点：
  1. 存储 403（StorageError 携带 op/status/errorCode/requestId）→ HTTP 502；
  2. body.detail 保留 status / errorCode / requestId / obs_error 白名单字段（可诊断）；
  3. body 内不出现 AccessKey / SecretKey / Signature 原值（脱敏器生效）；
  4. 非 StorageError（普通异常）→ 502 且 message 脱敏、无 obs_error（不伪造字段）；
  5. 上传与 by-id update 两条兜底同口径。
"""
import io
import os
import zipfile

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_skill_4413.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.api.main import app  # noqa: E402
from src.api.db_setup import init_database  # noqa: E402
from src.domains.runtime.storage import StorageError  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

init_database()

_client = TestClient(app)
USER_ID = 4413
SECRET_AK = "FAKEAK4413EXAMPLE"
SECRET_SK = "FAKESK4413PLACEHOLDER"


def _zip_bytes(skill_name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{skill_name}/SKILL.md",
                    f"---\nname: {skill_name}\ndescription: obs 502 repro\nversion: 1.0.0\n---\n\n# t\n")
        zf.writestr(f"{skill_name}/references/run.md", "# run")
    return buf.getvalue()


class DeniedStorage:
    """模拟 OBS 403：写失败抛带结构字段的 StorageError。"""

    def backend_name(self):
        return "obs"

    def read_bytes(self, key):
        return None

    def read_object(self, key):
        return None, "missing", None

    def save_bytes(self, key, data):
        raise StorageError(
            f"put {key} failed: status=403 kind=denied",
            op="put", key=key, status=403, error_code="AccessDenied",
            error_message=f"AccessKey={SECRET_AK} SecretKey={SECRET_SK} Signature=FAKESIG4413",
            request_id="rid-4413-upload", kind="denied")


class PlainBrokenStorage:
    """非 StorageError 的存储故障（应走通用脱敏分支，不伪造 obs_error）。"""

    def backend_name(self):
        return "obs"

    def read_bytes(self, key):
        return None

    def save_bytes(self, key, data):
        raise RuntimeError(f"boom SecretKey={SECRET_SK}")


@pytest.fixture(autouse=True)
def _auth_override():
    from src.api.deps import get_current_user_or_api_key, require_no_session_token

    def _user():
        return {"id": USER_ID, "username": "u4413", "is_admin": False}

    app.dependency_overrides[get_current_user_or_api_key] = _user
    app.dependency_overrides[require_no_session_token] = _user
    yield
    app.dependency_overrides.pop(get_current_user_or_api_key, None)
    app.dependency_overrides.pop(require_no_session_token, None)


@pytest.fixture(autouse=True)
def _patch_storage(monkeypatch):
    """默认让技能域存储返回 403 后端；用例可覆盖。"""
    import src.domains.runtime.storage as storage_mod

    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: DeniedStorage())
    yield


def _upload(skill_name: str):
    return _client.post("/api/skills/upload",
                        data={"scope": "user", "agent_type": "vod"},
                        files={"file": (f"{skill_name}.zip", _zip_bytes(skill_name),
                                        "application/zip")})


def _mk_skill_row(sname: str) -> int:
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type, skill_path, "
            "file_path, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,?,?,1)",
            (sname, sname, "desc", "vod", sname, f"skills/custom/{USER_ID}/{sname}/{sname}.zip",
             "user", str(USER_ID)))
        db.commit()
        return c.lastrowid


def _assert_diagnosable(payload: dict, op: str, request_id: str):
    assert payload["code"] == 502
    message = payload["message"]
    for token in (f"op={op}", "status=403", "errorCode=AccessDenied", f"requestId={request_id}"):
        assert token in message, f"{token} missing in: {message}"
    obs_error = payload.get("obs_error") or {}
    assert obs_error.get("op") == op
    assert obs_error.get("status") == 403
    assert obs_error.get("kind") == "denied"
    assert obs_error.get("errorCode") == "AccessDenied"
    assert obs_error.get("requestId") == request_id
    assert "key" not in obs_error, "502 body 不得回显对象键"


class TestUpload502:
    def test_upload_403_returns_diagnosable_502(self, caplog):
        name = "obs502upload"
        r = _upload(name)
        assert r.status_code == 502, r.text[:300]
        payload = r.json()["detail"]
        _assert_diagnosable(payload, "put", "rid-4413-upload")
        # 脱敏：凭据原值不得出现在响应体
        body_text = r.text
        assert SECRET_AK not in body_text and SECRET_SK not in body_text
        assert "Signature=FAKESIG4413" not in body_text
        # ERROR 级日志（含 exc_info）可定位
        assert any(rec.levelno == 40 and "skill upload storage failed" in rec.getMessage()
                   for rec in caplog.records)

    def test_upload_plain_exception_502_without_obs_error(self, monkeypatch):
        import src.domains.runtime.storage as storage_mod
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: PlainBrokenStorage())
        r = _upload("obs502plain")
        assert r.status_code == 502, r.text[:300]
        payload = r.json()["detail"]
        assert payload["code"] == 502
        assert "obs_error" not in payload
        assert SECRET_SK not in r.text


class TestByIdUpdate502:
    def test_update_403_returns_diagnosable_502(self, caplog):
        sname = "obs502update"
        sid = _mk_skill_row(sname)
        try:
            r = _client.post(f"/api/skills/by-id/{sid}/update",
                             data={"agent_type": "vod"},
                             files={"file": (f"{sname}.zip", _zip_bytes(sname),
                                             "application/zip")},
                             headers={"Authorization": "Bearer test-4413"})
            assert r.status_code == 502, r.text[:300]
            payload = r.json()["detail"]
            _assert_diagnosable(payload, "put", "rid-4413-upload")
            assert SECRET_AK not in r.text and SECRET_SK not in r.text
            assert any(rec.levelno == 40 and "skill update storage failed" in rec.getMessage()
                       for rec in caplog.records)
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM skill WHERE id=?", (sid,))
                db.commit()

class _PreReadStorage:
    """可编排预读三态的存储替身：save_bytes 记录调用，便于断言「覆盖前失败」。"""

    def __init__(self, kind: str, detail: dict | None = None):
        self.kind = kind
        self.detail = detail
        self.saves: list[bytes] = []

    def backend_name(self):
        return "obs"

    def read_object(self, key):
        return None, self.kind, self.detail

    def read_bytes(self, key):
        return None

    def save_bytes(self, key, data):
        self.saves.append(data)
        return key


def _pre_read_denied_detail():
    return {"op": "get", "status": 403, "kind": "denied",
            "errorCode": "AccessDenied", "requestId": "rid-4413-preread"}


class TestPreReadRollbackSafety:
    """Issue #4413 review Required：预读 denied/upstream 不得折叠成 None 后继续覆盖。"""

    def test_upload_denied_pre_read_fails_before_overwrite(self, monkeypatch):
        import src.domains.runtime.storage as storage_mod

        fake = _PreReadStorage("denied", _pre_read_denied_detail())
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: fake)

        r = _upload("obsprereaddenied")
        assert r.status_code == 502, r.text[:300]
        payload = r.json()["detail"]
        assert payload["code"] == 502
        obs_error = payload.get("obs_error") or {}
        assert obs_error.get("kind") == "denied"
        assert obs_error.get("status") == 403
        assert obs_error.get("errorCode") == "AccessDenied"
        assert obs_error.get("requestId") == "rid-4413-preread"
        assert fake.saves == [], "预读 denied 时不得覆盖既有对象"

    def test_update_upstream_pre_read_fails_before_overwrite(self, monkeypatch):
        import src.domains.runtime.storage as storage_mod

        sname = "obsprereadupstream"
        sid = _mk_skill_row(sname)
        detail = {"op": "get", "status": 503, "kind": "upstream",
                  "errorCode": "ServiceUnavailable", "requestId": "rid-4413-upstream"}
        fake = _PreReadStorage("upstream", detail)
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: fake)
        try:
            r = _client.post(f"/api/skills/by-id/{sid}/update",
                             data={"agent_type": "vod"},
                             files={"file": (f"{sname}.zip", _zip_bytes(sname),
                                             "application/zip")},
                             headers={"Authorization": "Bearer test-4413"})
            assert r.status_code == 502, r.text[:300]
            payload = r.json()["detail"]
            assert (payload.get("obs_error") or {}).get("kind") == "upstream"
            assert (payload.get("obs_error") or {}).get("status") == 503
            assert fake.saves == [], "预读 upstream 时不得覆盖既有对象"
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM skill WHERE id=?", (sid,))
                db.commit()

    def test_update_conflict_without_old_object_reports_not_rolled_back(self, monkeypatch):
        import src.domains.mgmt.user.db as user_db
        import src.domains.runtime.storage as storage_mod

        sname = "obsprereadmissing"
        sid = _mk_skill_row(sname)
        fake = _PreReadStorage("missing", None)  # missing 是唯一允许无旧值的档
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: fake)
        monkeypatch.setattr(user_db, "upsert_skill_obs",
                            lambda *a, **kw: sid + 100000)  # 冲突：返回不同 id
        try:
            r = _client.post(f"/api/skills/by-id/{sid}/update",
                             data={"agent_type": "vod"},
                             files={"file": (f"{sname}.zip", _zip_bytes(sname),
                                             "application/zip")},
                             headers={"Authorization": "Bearer test-4413"})
            assert r.status_code == 409, r.text[:300]
            message = r.json()["detail"]["message"]
            assert "未回滚" in message, message
            assert "已回滚" not in message, message
            assert len(fake.saves) == 1, "只写入新对象一次，不会伪造回滚"
        finally:
            with db_lock:
                db.cursor().execute("DELETE FROM skill WHERE id=?", (sid,))
                db.commit()
