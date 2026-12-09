"""Issue #6422：运行时 jq 可用性探针 / 启动告警回归。

覆盖 Spec 验收：
- jq 可用（真实可执行 + `-r .a` 还原 1）→ probe 判 ok；
- jq 为 exit-3 占位桩 / 空输出 / 取值异常 → probe 判 unavailable，退出码可见；
- check() 在不可用时通过 log 输出显式告警（含 "jq unavailable" 与修复建议），不抛异常。
"""
import pytest

from src.domains.runtime.engine import jq_guard


def _write_exe(tmp_path, body):
    path = tmp_path / "jq"
    path.write_text(body)
    path.chmod(0o755)
    return path


def _which(exe):
    return lambda name: str(exe) if name == "jq" else ""


@pytest.fixture(autouse=True)
def _clear_cache():
    jq_guard._CACHE.clear()
    yield
    jq_guard._CACHE.clear()


# ── 可用侧 ──────────────────────────────────────────────────────────────────

def test_probe_ok_with_real_jq(tmp_path):
    exe = _write_exe(tmp_path, "#!/bin/sh\n"
                              "if [ \"$1\" = \"--version\" ]; then echo 'jq-1.7.1'; exit 0; fi\n"
                              "cat >/dev/null; echo '1'\n")
    out = jq_guard.probe(which=_which(exe))
    assert out["status"] == jq_guard.STATUS_OK
    assert "jq-1.7.1" in out["version"]
    assert out["exit_code"] == 0


def test_check_ok_silent(tmp_path):
    exe = _write_exe(tmp_path, "#!/bin/sh\n"
                              "if [ \"$1\" = \"--version\" ]; then echo 'jq-1.7.1'; exit 0; fi\n"
                              "cat >/dev/null; echo '1'\n")
    messages = []
    out = jq_guard.check(log=messages.append,
                         probe_fn=lambda: jq_guard.probe(which=_which(exe)))
    assert out["status"] == jq_guard.STATUS_OK
    assert messages == []


# ── 不可用侧 ────────────────────────────────────────────────────────────────

def test_probe_unavailable_on_exit3_stub(tmp_path):
    exe = _write_exe(tmp_path, "#!/bin/sh\nexit 3\n")
    out = jq_guard.probe(which=_which(exe))
    assert out["status"] == jq_guard.STATUS_UNAVAILABLE
    assert out["exit_code"] == 3
    assert "exited 3" in out["reason"]


def test_probe_unavailable_on_empty_version(tmp_path):
    exe = _write_exe(tmp_path, "#!/bin/sh\nexit 0\n")
    out = jq_guard.probe(which=_which(exe))
    assert out["status"] == jq_guard.STATUS_UNAVAILABLE
    assert "empty output" in out["reason"]


def test_probe_unavailable_on_bad_extraction(tmp_path):
    exe = _write_exe(tmp_path, "#!/bin/sh\n"
                              "if [ \"$1\" = \"--version\" ]; then echo 'jq-1.7.1'; exit 0; fi\n"
                              "cat >/dev/null; exit 0\n")
    out = jq_guard.probe(which=_which(exe))
    assert out["status"] == jq_guard.STATUS_UNAVAILABLE
    assert "returned" in out["reason"]


def test_probe_unavailable_when_jq_missing():
    out = jq_guard.probe(which=lambda name: "")
    assert out["status"] == jq_guard.STATUS_UNAVAILABLE
    assert "not found in PATH" in out["reason"]


def test_check_warns_on_stub():
    messages = []

    def _stub_probe():
        return {"status": jq_guard.STATUS_UNAVAILABLE, "executable": "/usr/bin/jq",
                "version": "", "reason": "jq --version exited 3", "exit_code": 3,
                "stderr": ""}

    out = jq_guard.check(log=messages.append, probe_fn=_stub_probe)
    assert out["status"] == jq_guard.STATUS_UNAVAILABLE
    assert len(messages) == 1
    text = messages[0]
    assert "jq unavailable" in text
    assert "exit=3" in text
    assert "apt-get install -y jq" in text


# ── 缓存 ────────────────────────────────────────────────────────────────────

def test_check_caches_probe_result():
    calls = []

    def _probe():
        calls.append(1)
        return {"status": jq_guard.STATUS_OK, "executable": "/usr/bin/jq",
                "version": "jq-1.7.1", "reason": "", "exit_code": 0, "stderr": ""}

    jq_guard.check(probe_fn=_probe)
    jq_guard.check(probe_fn=_probe)
    assert len(calls) == 1