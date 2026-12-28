import base64
import builtins
import io
import json
import os

import pytest


@pytest.fixture
def gbk_default(monkeypatch):
    real_open = io.open

    def _open(file, mode="r", buffering=-1, encoding=None, errors=None,
              newline=None, closefd=True, opener=None):
        if "b" not in mode and encoding in (None, "locale"):
            encoding = "gbk"
        return real_open(file, mode, buffering, encoding, errors, newline,
                         closefd, opener)

    monkeypatch.setattr(builtins, "open", _open)
    monkeypatch.setattr(io, "open", _open)
    return real_open


def test_worker_whoami_cache_roundtrip_non_utf8_default(tmp_path, monkeypatch, gbk_default):
    from src.domains.runtime.engine import cloud_worker

    monkeypatch.setattr(
        cloud_worker, "_whoami_json_path", lambda: str(tmp_path / "whoami.json")
    )
    payload = {
        "credential_id": "cred-1",
        "name": "凭据-🚀-Привет",
        "cred_type": "platform",
        "platform": "gitcode",
        "scope": "global",
        "credential_uid": "uid-1",
    }
    cloud_worker._write_whoami_cache(payload)
    assert cloud_worker._read_whoami_cache() == payload


def test_audit_logger_roundtrip_non_utf8_default(tmp_path, gbk_default):
    from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
    from src.domains.runtime.agents.sandbox.audit import FileAuditLogger

    logger = FileAuditLogger(str(tmp_path / "audit.jsonl"))
    logger.log(
        AuditEvent(
            ts="2026-01-01T00:00:01Z",
            task_id="task-🚀",
            kind=AuditKind.SANDBOX_ACCESS,
            outcome="allow",
            host="example.com",
            method="GET",
            path="/x/🔥",
        )
    )
    logger._writer.flush()
    assert logger.verify()
    events = logger.get_events_by_task("task-🚀")
    assert len(events) == 1
    assert events[0]["path"] == "/x/🔥"


def test_sandbox_config_and_fact_reads_non_utf8_default(tmp_path, monkeypatch, gbk_default):
    from src.domains.runtime.agents.sandbox import bootstrap
    from src.domains.runtime.agents.sandbox.backends.cubesandbox import CubeSandboxProvider
    from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxProvider

    devbox_cfg = {
        "api_url": "https://devbox.example.com",
        "api_key": "k",
        "name": "devbox-🚀",
    }
    (tmp_path / "devbox-config.json").write_text(
        json.dumps(devbox_cfg, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setenv("GRAPE_CONFIG_DIR", str(tmp_path))
    assert DevBoxProvider._load_config(None) == devbox_cfg

    monkeypatch.chdir(tmp_path)
    (tmp_path / "configs").mkdir()
    cube_cfg = {"api_url": "https://cube.example.com", "name": "cube-🚀"}
    (tmp_path / "configs" / "cubesandbox-config.json").write_text(
        json.dumps(cube_cfg, ensure_ascii=False), encoding="utf-8"
    )
    assert CubeSandboxProvider._load_config() == cube_cfg

    facts = {
        "sandbox": "/var/log/🚀-audit.jsonl",
        "ext": "/var/log/🚀-ext.jsonl",
    }
    (tmp_path / "sandbox-audit-paths.json").write_text(
        json.dumps(facts, ensure_ascii=False), encoding="utf-8"
    )
    monkeypatch.setenv(bootstrap.AUDIT_PATH_FACT_DIR_ENV, str(tmp_path))
    assert bootstrap._read_published_audit_path("sandbox") == facts["sandbox"]


def test_legacy_gbk_audit_log_read_migrate_and_verify(tmp_path):
    from src.domains.runtime.agents.common.audit import AuditEvent, AuditKind
    from src.domains.runtime.agents.sandbox.audit import (
        FileAuditLogger,
        ReadOnlyAuditLog,
    )

    path = tmp_path / "sandbox-audit.jsonl"
    writer = FileAuditLogger(str(path))
    writer.log(
        AuditEvent(
            ts="2026-01-01T00:00:01Z",
            task_id="legacy-task",
            kind=AuditKind.SANDBOX_ACCESS,
            outcome="allow",
            host="example.com",
            method="GET",
            path="/数据/旧审计",
        )
    )
    writer._writer.flush()
    path.write_bytes(path.read_bytes().decode("utf-8").encode("gbk"))

    events = ReadOnlyAuditLog(str(path)).get_events_by_task("legacy-task")
    assert len(events) == 1
    assert events[0]["path"] == "/数据/旧审计"

    upgraded = FileAuditLogger(str(path))
    assert upgraded.verify()
    upgraded.log(
        AuditEvent(
            ts="2026-01-01T00:00:02Z",
            task_id="legacy-task",
            kind=AuditKind.SANDBOX_ACCESS,
            outcome="allow",
            host="example.com",
            method="GET",
            path="/数据/新审计",
        )
    )
    upgraded._writer.flush()
    assert upgraded.verify()
    raw = path.read_bytes().decode("utf-8")
    assert "/数据/旧审计" in raw
    assert "/数据/新审计" in raw
    assert len(upgraded.get_events_by_task("legacy-task")) == 2


def test_crypto_config_loads_non_utf8_default(tmp_path, monkeypatch, gbk_default):
    import src.kernel.crypto as crypto

    key_b64 = base64.urlsafe_b64encode(os.urandom(32)).decode()
    cfg_path = tmp_path / "crypto.json"
    cfg_path.write_text(
        json.dumps({"encryption_key": key_b64, "note": "ключ-🚀"}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.chmod(cfg_path, 0o600)
    monkeypatch.setattr(crypto, "_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(crypto, "_aesgcm", None)
    monkeypatch.setattr(crypto, "_key", None)
    monkeypatch.delenv("GRAPE_DB_ENCRYPTION_KEY", raising=False)
    encrypted = crypto.encrypt("secret-🚀")
    assert crypto.decrypt(encrypted) == "secret-🚀"


class _FakePtyHandle:
    def __init__(self, payload_bytes):
        self._payload = payload_bytes

    def __iter__(self):
        return iter([self._payload])

    def send_stdin(self, data):
        pass

    def wait(self):
        return 0

    def kill(self):
        pass


class _PtySandbox:
    platform = "fake-pty"
    provider_name = "fake-pty"
    repo_dir = "/repo"
    _sandbox_id = "sbx-pty"
    _credentials = {}
    _init_envs = {}

    def __init__(self, done_line):
        self.written = {}
        self._done_line = done_line

    def supports_pty(self):
        return True

    def refresh(self, duration=None):
        return True

    def configure_repo(self, **kwargs):
        return None

    def file_exists(self, path):
        return False

    def run_command(self, cmd, **kwargs):
        class _R:
            stdout = "exists"

        return _R()

    def write_file(self, path, content):
        self.written[path] = content

    def pty_create(self, **kwargs):
        return _FakePtyHandle(self._done_line.encode("utf-8"))


def test_cloud_pty_wrapper_read_under_non_utf8_default(gbk_default):
    from pathlib import Path

    from src.domains.runtime.agents import executor
    from src.domains.runtime.engine.opencode import OpencodeRuntime

    wrappers = Path(executor.__file__).parent / "sandbox" / "wrappers"
    done_line = json.dumps({"type": "done", "exit_code": 0,
                            "session_id": "s1", "errors": []}) + "\n"
    sandbox = _PtySandbox(done_line)

    list(executor._run_cloud_sandbox(
        sandbox, OpencodeRuntime(), "hi", "/repo", {}, "sess-1",
        "[t] ", 30, "sess-1"))

    assert sandbox.written["/tmp/opencode_wrapper.py"] == (
        wrappers / "opencode_wrapper.py").read_text(encoding="utf-8")
    assert sandbox.written["/tmp/_ndjson_common.py"] == (
        wrappers / "_ndjson_common.py").read_text(encoding="utf-8")
