"""评审第 4 组（3）：pull_worker 自升级信任链（HTTPS + sha256 + systemd-run）。

The pull worker downloads /api/runtime/install-pull and executes it as root.
These tests pin the gates added in ``_maybe_self_upgrade``:

- plain HTTP follows an HTTP controller base, or the single explicit GRAPE_ALLOW_INSECURE_HTTP opt-in;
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


def test_self_upgrade_http_controller_base_remains_compatible(monkeypatch, tmp_path):
    pull_worker, spawned, audits = _setup(monkeypatch, tmp_path)
    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    pull_worker._maybe_self_upgrade(_Client("http://ctrl.test"), "new")
    assert len(spawned) == 1, "已配置 HTTP 控制面的既有 pull worker 升级必须保持可用"
    assert audits == []
    assert spawned[0][0] == "systemd-run"


def test_check_install_url_refuses_http_mismatch(monkeypatch):
    from src.kernel.upgrade_trust import check_install_url

    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    allowed, reason = check_install_url("http://evil.test/install", configured_base="https://ctrl.test")
    assert not allowed
    assert "got http scheme" in reason


def test_check_install_url_refuses_http_without_http_base(monkeypatch):
    from src.kernel.upgrade_trust import check_install_url

    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    allowed, _reason = check_install_url("http://ctrl.test/install", configured_base="")
    assert not allowed


def test_check_install_url_refuses_http_other_origin(monkeypatch):
    from src.kernel.upgrade_trust import check_install_url

    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    allowed, _reason = check_install_url("http://evil.test/install",
                                         configured_base="http://ctrl.test")
    assert not allowed
    allowed, _reason = check_install_url("http://ctrl.test:9000/install",
                                         configured_base="http://ctrl.test")
    assert not allowed
    allowed, _reason = check_install_url("http://ctrl.test:8080/install",
                                         configured_base="http://ctrl.test:8080")
    assert allowed


def test_check_install_url_http_opt_in_runs(monkeypatch):
    from src.kernel.upgrade_trust import check_install_url

    monkeypatch.setenv("GRAPE_ALLOW_INSECURE_HTTP", "1")
    assert check_install_url("http://ctrl.test/install", configured_base="https://ctrl.test")[0]


def test_check_install_url_malformed_url_or_port_denies_without_raising(monkeypatch):
    from src.kernel.upgrade_trust import check_install_url

    monkeypatch.delenv("GRAPE_ALLOW_INSECURE_HTTP", raising=False)
    for url, base in (
        ("http://ctrl.test:99999/install", "http://ctrl.test"),
        ("http://ctrl.test:notaport/install", "http://ctrl.test:notaport"),
        ("http://[::1/install", "http://ctrl.test"),
        ("http:///install", ""),
    ):
        allowed, _reason = check_install_url(url, configured_base=base)
        assert not allowed, (url, base)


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