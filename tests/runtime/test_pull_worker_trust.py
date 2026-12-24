"""评审第 4 组（3）：pull_worker 自升级信任链（HTTPS + sha256 + systemd-run）。

The pull worker downloads /api/runtime/install-pull and executes it as root.
These tests pin the gates added in ``_maybe_self_upgrade``:

- plain HTTP is refused by default (explicit GRAPE_ALLOW_INSECURE opt-in only);
- a configured GRAPE_PULL_WORKER_SHA256 that does not match is refused;
- a missing pin still proceeds over HTTPS (matching the full-worker download),
  so existing pull workers without the env keep self-upgrading;
- a matching pin launches the bootstrap through systemd-run (mocked), preserving
  the existing heartbeat self-upgrade semantics.
"""
from __future__ import annotations

import hashlib
import os
import tempfile

_BODY = b"#!/bin/bash\nexit 0\n"
_SHA = hashlib.sha256(_BODY).hexdigest()


class _Client:
    token = "rta_machine_x"

    def __init__(self, base: str):
        self.base = base


def _setup(monkeypatch, tmp_path):
    from src.domains.runtime.engine import pull_worker

    spawned: list = []
    audits: list = []

    class _Resp:
        def read(self):
            return _BODY

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(pull_worker, "_local_version", lambda: "old")
    # systemd path explicitly mocked (requirement: mock systemd-run).
    monkeypatch.setattr(pull_worker.shutil, "which", lambda _n: "/usr/bin/systemd-run")
    monkeypatch.setattr(pull_worker.subprocess, "Popen",
                        lambda cmd, **kw: spawned.append(cmd) or True)
    real_tmp = tempfile.NamedTemporaryFile
    monkeypatch.setattr(tempfile, "NamedTemporaryFile",
                        lambda *a, **k: real_tmp("w", suffix=".sh", delete=False,
                                                 dir=str(tmp_path)))
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda url, timeout=None, context=None: _Resp())
    monkeypatch.setattr(pull_worker, "_audit_upgrade_rejected",
                        lambda reason, detail: audits.append((reason, detail)))
    pull_worker._maybe_self_upgrade.last_try = 0.0
    return pull_worker, spawned, audits


def test_self_upgrade_refuses_http_by_default(monkeypatch, tmp_path, caplog):
    pull_worker, spawned, audits = _setup(monkeypatch, tmp_path)
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE", raising=False)
    monkeypatch.setenv("GRAPE_PULL_WORKER_SHA256", _SHA)
    pull_worker._maybe_self_upgrade(_Client("http://ctrl.test"), "new")
    assert spawned == [], "http 下载默认必须拒绝执行"
    assert audits and audits[0][0] == "insecure_url", audits
    assert any("insecure_url" in str(r.message) for r in caplog.records)


def test_self_upgrade_http_opt_in_still_runs(monkeypatch, tmp_path):
    pull_worker, spawned, _audits = _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("GRAPE_ALLOW_INSECURE", "1")
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("GRAPE_PULL_WORKER_SHA256", _SHA)
    pull_worker._maybe_self_upgrade(_Client("http://ctrl.test"), "new")
    assert len(spawned) == 1, "显式 GRAPE_ALLOW_INSECURE=1 时才允许 http"
    assert spawned[0][0] == "systemd-run"


def test_self_upgrade_http_accepts_provider_opt_in_alias(monkeypatch, tmp_path):
    pull_worker, spawned, audits = _setup(monkeypatch, tmp_path)
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE", raising=False)
    monkeypatch.setenv("GRAPE_ALLOW_INSECURE_HTTP", "1")
    monkeypatch.setenv("GRAPE_PULL_WORKER_SHA256", _SHA)
    pull_worker._maybe_self_upgrade(_Client("http://ctrl.test"), "new")
    assert len(spawned) == 1, "已开启内网 HTTP 的部署无需再配第二个开关"
    assert audits == []
    assert spawned[0][0] == "systemd-run"


def test_self_upgrade_runs_without_sha256_pin(monkeypatch, tmp_path):
    pull_worker, spawned, audits = _setup(monkeypatch, tmp_path)
    monkeypatch.delenv("GRAPE_PULL_WORKER_SHA256", raising=False)
    pull_worker._maybe_self_upgrade(_Client("https://ctrl.test"), "new")
    assert len(spawned) == 1, "未配置 sha256 钉时 HTTPS 下载仍须可自升级"
    assert audits == []


def test_self_upgrade_refuses_mismatched_sha256(monkeypatch, tmp_path, caplog):
    pull_worker, spawned, audits = _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("GRAPE_PULL_WORKER_SHA256", "0" * 64)
    pull_worker._maybe_self_upgrade(_Client("https://ctrl.test"), "new")
    assert spawned == [], "sha256 不匹配必须拒绝执行"
    assert audits and audits[0][0] == "sha256_mismatch", audits
    assert audits[0][1]["expected"] == "0" * 64
    assert audits[0][1]["actual"] == _SHA
    assert any("sha256_mismatch" in str(r.message) for r in caplog.records)


def test_self_upgrade_runs_when_sha256_matches(monkeypatch, tmp_path):
    pull_worker, spawned, audits = _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("GRAPE_PULL_WORKER_SHA256", _SHA)
    pull_worker._maybe_self_upgrade(_Client("https://ctrl.test"), "new")
    assert audits == []
    assert len(spawned) == 1
    cmd = spawned[0]
    assert cmd[0] == "systemd-run" and "--unit" in cmd
    assert cmd[-6] == "bash"
    assert cmd[-5].endswith(".sh")
    assert cmd[-4:] == ["--token", "rta_machine_x",
                        "--server", "https://ctrl.test"]
    # bootstrap script was downloaded once and left for the transient unit.
    assert os.path.isfile(cmd[-5])