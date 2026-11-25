# -*- coding: utf-8 -*-
"""Issue #4413 S7：本小时 50 个失败请求的等价载荷回放（离线等价回放）。

事故形态（2026-11-25 17:31–18:03 CST，4 台主控）：
  - 25 次技能上传（web）502、15 次技能 by-id update 502、10 次附件预上传 403→500；
  - 52 次技能门禁阻断 `no readable obs object`（存储故障被说成缺包）。

回放口径：用与现场等价的 **对象键形状 + 写入/读取序列** 逐条重放，断言
  1. 50/50 条都产出可诊断字段（op/status/kind/errorCode/requestId 齐全，且 ERROR 日志可检索）；
  2. 50/50 条都计入 `grape_obs_op_failures_total{kind="denied"}`（可告警）；
  3. 附件路径（10 条）的 StorageError 带同一套字段（500 的日志/指标侧可定位）；
  4. 技能路径（25 条）门禁文案为「OBS 访问失败（非缺包）」，**0 条**出现 re-upload。
"""
import logging
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("OBS_PREFIX", "grape/test")

import pytest  # noqa: E402
from prometheus_client import CollectorRegistry  # noqa: E402

from src.domains.runtime.engine.service import verify_skill_materializable  # noqa: E402
from src.domains.runtime.storage import StorageError  # noqa: E402
import src.domains.runtime.storage.obs as obs_mod  # noqa: E402
import src.kernel.obs_metrics as obs_metrics  # noqa: E402
from src.kernel.session_manager import db, db_lock  # noqa: E402

LOGGER = "devops-bot"
SUFFIX = uuid.uuid4().hex[:6]


def _build_payloads() -> list[dict]:
    """50 条等价载荷：25 技能上传 + 15 by-id update + 10 附件预上传。"""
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
    """门禁/附件路径用的后端替身（403 denied，字段与 ObsStorage 同形）。"""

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
    """注册一个独立 registry，回放期间可精确读计数。"""
    reg = CollectorRegistry()
    monkeypatch.setattr(obs_metrics, "_INSTALLS", [])
    obs_metrics.install(reg)
    return reg


def _obs_storage(monkeypatch, request_id):
    import src.kernel.config as _cfg
    monkeypatch.setattr(_cfg, "OBS_PREFIX", "grape/test")
    monkeypatch.setattr(obs_mod, "ObsClient", lambda **kw: DeniedClient(request_id))
    return obs_mod.ObsStorage(endpoint="https://obs.cn-north-4.myhuaweicloud.com",
                              bucket="obs-grape-dev-file", access_key="AK",
                              secret_key="SK", prefix="grape/test")


def test_replay_50_write_failures_are_diagnosable(metric_registry, caplog, monkeypatch):
    """50/50 条：结构化 ERROR + 完整字段 + 指标计数。"""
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
        # 4 要素齐全 + 分档（现场形态 = 403 denied）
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
    # ERROR 日志逐条可检索（抽样校验首/末条，避免逐条字符串拼接噪声）
    lines = [r.getMessage() for r in caplog.records
             if r.levelno == logging.ERROR and "obs_op_failed" in r.getMessage()]
    assert len(lines) == 50, f"expect 50 obs_op_failed ERROR lines, got {len(lines)}"
    assert "op=put" in lines[0] and "status=403" in lines[0]
    assert "requestId=rid-att" in lines[-1]
    # 指标：50 次 denied 全部计入（可告警）
    assert metric_registry.get_sample_value(
        obs_metrics.FAILURES_METRIC,
        {"op": "put", "status": "403", "kind": "denied"}) == 50.0
    assert metric_registry.get_sample_value(
        f"{obs_metrics.DURATION_METRIC}_count", {"op": "put"}) == 50.0


def test_replay_attachment_paths_carry_diagnostics(monkeypatch):
    """附件预上传路径（10 条）：StorageError 带同一套字段（500 的日志/指标侧可定位）。"""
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
    """技能路径（25 条）：门禁在 OBS 403 时输出「OBS 访问失败（非缺包）」，0 条 re-upload。"""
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