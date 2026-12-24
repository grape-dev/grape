import logging
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("OBS_PREFIX", "grape/test")

import pytest
from prometheus_client import CollectorRegistry

from src.domains.runtime.engine.service import verify_skill_materializable
from src.domains.runtime.storage import StorageError
import src.domains.runtime.storage.obs as obs_mod
import src.kernel.obs_metrics as obs_metrics
from src.kernel.session_manager import db, db_lock

LOGGER = "devops-bot"
SUFFIX = uuid.uuid4().hex[:6]


def _build_payloads() -> list[dict]:
    items: list[dict] = []
    for i in range(25):
        name = f"rpl4413u{i}-{SUFFIX}"
        items.append({
            "kind": "skill_upload", "skill": name,
            "key": f"grape/test/skills/custom/8/{name}/{name}.zip",
            "op": "put", "request_id": f"rid-up-{SUFFIX}-{i}",
        })
    for i in range(15):
        name = f"rpl4413x{i}-{SUFFIX}"
        items.append({
            "kind": "skill_update", "skill": name,
            "key": f"grape/test/skills/custom/8/{name}/{name}.zip",
            "op": "put", "request_id": f"rid-upd-{SUFFIX}-{i}",
        })
    for i in range(10):
        items.append({
            "kind": "attachment",
            "key": f"grape/test/attachments/gitcode/org/repo/pending-{SUFFIX}-{i}.bin",
            "op": "put", "request_id": f"rid-att-{SUFFIX}-{i}",
        })
    return items


PAYLOADS = _build_payloads()


class FakeResp:
    def __init__(self, status, error_code="", error_message="", request_id=""):
        self.status = status
        self.errorCode = error_code
        self.errorMessage = error_message
        self.requestId = request_id
        self.header = []
        self.body = None


class DeniedClient:
    def __init__(self, request_id):
        self.request_id = request_id

    def putObject(self, bucket, key, content, **kw):
        return FakeResp(403, "AccessDenied", "Access denied", self.request_id)


class DeniedStorage:

    def __init__(self, request_id="rid-gate-replay"):
        self.request_id = request_id

    def backend_name(self):
        return "obs"

    def read_object(self, key):
        return None, "denied", {"op": "get", "status": 403, "kind": "denied",
                                "errorCode": "AccessDenied",
                                "requestId": self.request_id}

    def read_bytes(self, key):
        return None

    def save_bytes(self, key, data):
        raise StorageError(f"put {key} failed: status=403 kind=denied", op="put", key=key,
                           status=403, error_code="AccessDenied", error_message="Access denied",
                           request_id=self.request_id, kind="denied")


@pytest.fixture
def metric_registry(monkeypatch):
    reg = CollectorRegistry()
    monkeypatch.setattr(obs_metrics, "_INSTALLS", [])
    obs_metrics.install(reg)
    return reg


def _obs_storage(monkeypatch, request_id):
    import src.kernel.config as _cfg
    monkeypatch.setattr(_cfg, "OBS_PREFIX", "grape/test")
    monkeypatch.setattr(obs_mod, "ObsClient", lambda **kw: DeniedClient(request_id))
    return obs_mod.ObsStorage(endpoint="https://obs.cn-north-4.myhuaweicloud.com",
                              bucket="example-bucket", access_key="AK",
                              secret_key="SK", prefix="grape/test")


def test_replay_50_write_failures_are_diagnosable(metric_registry, caplog, monkeypatch):
    assert len(PAYLOADS) == 50
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    diagnosable = 0
    reupload_mentions = 0
    for i, item in enumerate(PAYLOADS):
        request_id = f"{item['request_id']}-{i}"
        storage = _obs_storage(monkeypatch, request_id)
        with pytest.raises(StorageError) as ei:
            storage.save_bytes(item["key"], b"zip-bytes")
        err = ei.value
        assert err.op == item["op"] and err.status == 403
        assert err.kind == "denied" and err.error_code == "AccessDenied"
        assert err.request_id == request_id
        diag = err.diagnostics()
        assert diag["op"] and diag["errorCode"] and diag["requestId"] and diag["kind"]
        diagnosable += 1
        if "re-upload" in str(err):
            reupload_mentions += 1
    assert diagnosable == 50
    assert reupload_mentions == 0
    lines = [r.getMessage() for r in caplog.records
             if r.levelno == logging.ERROR and "obs_op_failed" in r.getMessage()]
    assert len(lines) == 50, f"expect 50 obs_op_failed ERROR lines, got {len(lines)}"
    assert "op=put" in lines[0] and "status=403" in lines[0]
    assert "requestId=rid-att" in lines[-1]
    assert metric_registry.get_sample_value(
        obs_metrics.FAILURES_METRIC,
        {"op": "put", "status": "403", "kind": "denied"}) == 50.0
    assert metric_registry.get_sample_value(
        f"{obs_metrics.DURATION_METRIC}_count", {"op": "put"}) == 50.0


def test_replay_attachment_paths_carry_diagnostics(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    from src.domains.runtime.issues_center import _attach_save

    attachments = [p for p in PAYLOADS if p["kind"] == "attachment"]
    assert len(attachments) == 10
    monkeypatch.setattr(storage_mod, "get_storage", lambda: DeniedStorage("rid-attach"))
    for item in attachments:
        filename = item["key"].rsplit("/", 1)[-1]
        with pytest.raises(StorageError) as ei:
            _attach_save("org", "repo", "pending", filename, b"attachment-bytes")
        err = ei.value
        assert err.op == "put" and err.status == 403 and err.kind == "denied"
        assert err.error_code == "AccessDenied" and err.request_id == "rid-attach"


def test_replay_skill_gate_never_says_reupload(monkeypatch):
    import src.domains.runtime.storage as storage_mod

    uploads = [p for p in PAYLOADS if p["kind"] == "skill_upload"]
    assert len(uploads) == 25
    created: list[int] = []
    try:
        with db_lock:
            c = db.cursor()
            for item in uploads:
                c.execute(
                    "INSERT INTO skill (skill_name, display_name, description, agent_type, "
                    "skill_path, file_path, scope, owner_id, is_active) VALUES (?,?,?,?,?,?,?,?,1)",
                    (item["skill"], item["skill"], "replay", "vod", item["skill"],
                     item["key"], "user", "8"))
                created.append(c.lastrowid)
            db.commit()
        monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: DeniedStorage())
        blocked = 0
        for item, sid in zip(uploads, created):
            ok, reason, _sid = verify_skill_materializable(item["skill"], skill_id=sid,
                                                           user_id=8)
            assert not ok
            assert "OBS access failed" in reason and "obs_denied" in reason
            assert "status=403" in reason and "errorCode=AccessDenied" in reason
            assert "re-upload" not in reason, reason
            blocked += 1
        assert blocked == 25
    finally:
        with db_lock:
            for sid in created:
                db.cursor().execute("DELETE FROM skill WHERE id=?", (sid,))
            db.commit()
