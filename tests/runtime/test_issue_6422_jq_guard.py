"""Issue #6422：运行时 jq 可用性探针 / 启动告警回归。

覆盖 Spec 验收：
- jq 可用（真实可执行 + `-r .a` 还原 1）→ probe 判 ok；
- jq 为 exit-3 占位桩 / 空输出 / 取值异常 → probe 判 unavailable，退出码可见；
- check() 在不可用时通过 log 输出显式告警（含 "jq unavailable" 与修复建议），不抛异常。

PR #3427 复审追加：
- 告警里的修复命令必须能在非 root worker（安装期 + 运行期常态）照抄执行（GC-3427-1）；
- 判据只有一份实现在本模块内，构建期（deploy/Dockerfile）与安装期
  （scripts/install-worker.sh）复用而非各写一份（F2 / REQ-D14）。
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.domains.runtime.engine import jq_guard

_ROOT = Path(__file__).resolve().parents[2]
_MODULE = Path(jq_guard.__file__)


def _write_exe(tmp_path, body):
    path = tmp_path / "jq"
    path.write_text(body)
    path.chmod(0o755)
    return path


def _which(exe):
    return lambda name: str(exe) if name == "jq" else ""


def _run_module(exe_dir):
    """以命令行入口跑模块（构建期与安装期用的正是这条路径）。"""
    return subprocess.run(
        [sys.executable, str(_MODULE)], check=False, capture_output=True, text=True,
        env={**os.environ, "PATH": f"{exe_dir}:{os.environ.get('PATH', '')}"},
    )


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
    # worker 常以非 root 运行：修复命令不带 sudo 等于照抄不可执行（PR #3427 GC-3427-1）
    assert "sudo apt-get install -y jq" in text


def test_cli_entry_reports_usable_jq(tmp_path):
    """命令行入口：可用即退出 0，构建期断言据此放行。"""
    _write_exe(tmp_path, "#!/bin/sh\n"
                         "if [ \"$1\" = \"--version\" ]; then echo 'jq-1.7.1'; exit 0; fi\n"
                         "cat >/dev/null; echo '1'\n")
    out = _run_module(tmp_path)
    assert out.returncode == 0, out.stderr
    assert "jq usable" in out.stdout


def test_cli_entry_fails_build_on_stub(tmp_path):
    """占位桩必须让构建期断言非零退出，并把修复命令打到构建日志里。"""
    _write_exe(tmp_path, "#!/bin/sh\nexit 3\n")
    out = _run_module(tmp_path)
    assert out.returncode == 1
    assert "jq unavailable" in out.stderr
    assert "sudo apt-get install -y jq" in out.stderr


def test_jq_judgement_single_source():
    """构建期/安装期复用本模块的判据，不得各自再写一份（PR #3427 F2 / REQ-D14）。"""
    dockerfile = (_ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    installer = (_ROOT / "scripts" / "install-worker.sh").read_text(encoding="utf-8")
    assert "src/domains/runtime/engine/jq_guard.py" in dockerfile
    # 构建期不再带判据副本：探针输入只应在本模块里出现
    assert jq_guard.PROBE_INPUT not in dockerfile
    assert "from src.domains.runtime.engine.jq_guard import" in installer
    if "jq -r .a" in installer:  # 旧包兜底仍在时，必须与模块同口径
        assert jq_guard.PROBE_INPUT in installer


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
