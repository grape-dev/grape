"""Issue #6422 复审：安装段包管理器超时/归因回归。

审查意见（PR #3427 Required）：jq 安装段对 apt/yum/apk 无总超时上界、无单请求
超时、stderr 全丢弃——受限网络下把「jq 装不上」放大成「升级流程挂住」。收敛为
统一 pkg_install() 后必须可证伪：

- 正常网络：安装成功，apt 带单请求超时与锁等待；
- 不可达镜像：在预算内返回，退出码 124 记为超时，stderr 尾部进日志；
- 非超时失败：只重试一次；
- 冷镜像：仅当出现 Unable to locate package 才补一次有界 apt-get update；
- sshpass 安装失败不得再打印 installed（静默成功修复）；
- 受限网络兜底：包内 jq-<arch>/jq 可被安装并立即可用。
"""
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "install-worker.sh"


def _script() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _extract_region(start_marker: str, end_marker: str) -> str:
    text = _script()
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


def _extract_function(name: str) -> str:
    text = _script()
    marker = f"{name}() {{"
    start = text.index(marker)
    depth = 0
    for i in range(start + len(marker) - 1, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"未定位 {name} 的闭合大括号")


def _write_exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run(harness: str, tmp_path: Path, extra_env: dict | None = None):
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ.get('PATH', '')}",
        "TMPDIR": str(tmp_path),
        "LOG": str(tmp_path / "log.txt"),
        "CALLS": str(tmp_path / "calls.txt"),
        "MARK": str(tmp_path / "marker"),
        "INDEX": str(tmp_path / "index-ready"),
        **(extra_env or {}),
    }
    r = subprocess.run(["bash", "-c", harness], check=False, capture_output=True, text=True,
                       env=env, timeout=60)
    log = (tmp_path / "log.txt").read_text() if (tmp_path / "log.txt").exists() else ""
    calls = (tmp_path / "calls.txt").read_text().splitlines() if (tmp_path / "calls.txt").exists() else []
    return r, log, calls


def _pkg_harness(body: str) -> str:
    block = _extract_region("# ===== 5.4 包管理器安装助手", "# ===== 5.5 安装 bwrap")
    return f"""set -euo pipefail
log() {{ echo "$*" >> "$LOG"; }}
{block}
ROOT_MODE=1
{body}
"""


def test_apt_install_carries_request_timeout_and_lock_wait(tmp_path):
    _write_exe(tmp_path / "bin" / "apt-get", "#!/bin/sh\necho \"$*\" >> \"$CALLS\"\nexit 0\n")
    r, _log, calls = _run(_pkg_harness("pkg_install apt jq"), tmp_path)
    assert r.returncode == 0, r.stderr
    assert len(calls) == 1
    assert "install" in calls[0] and "jq" in calls[0]
    for opt in ("-o DPkg::Lock::Timeout=30", "-o Acquire::Retries=1",
                "-o Acquire::http::Timeout=15", "-o Acquire::https::Timeout=15"):
        assert opt in calls[0], f"apt 安装缺少单请求/锁等待参数: {calls[0]}"


def test_unreachable_mirror_returns_within_budget_and_attributes_timeout(tmp_path):
    # 真实 timeout 包裹：1s 预算内杀掉 sleep 5 的 apt-get，退出码 124。
    _write_exe(tmp_path / "bin" / "apt-get",
               "#!/bin/sh\necho \"$*\" >> \"$CALLS\"\n"
               "echo 'E: Failed to fetch http://mirror.example/jq' >&2\n"
               "echo 'E: Connection timed out' >&2\nsleep 5\n")
    r, log, calls = _run(
        _pkg_harness('pkg_install apt jq && echo "rc=0" >> "$LOG" || echo "rc=$?" >> "$LOG"'),
        tmp_path, {"GRAPE_PKG_INSTALL_TIMEOUT": "1"})
    assert r.returncode == 0, r.stderr
    assert "rc=124" in log, log
    assert "timed out after 1s" in log, log
    assert "Connection timed out" in log, f"stderr 尾部应进日志: {log}"
    assert len(calls) == 1, f"超时不得重试: {calls}"


def test_transient_failure_retries_once_then_succeeds(tmp_path):
    _write_exe(tmp_path / "bin" / "apt-get",
               "#!/bin/sh\necho \"$*\" >> \"$CALLS\"\n"
               "if [ -f \"$MARK\" ]; then exit 0; fi\n"
               "touch \"$MARK\"\n"
               "echo 'E: Could not get lock /var/lib/dpkg/lock-frontend' >&2\nexit 100\n")
    r, log, calls = _run(_pkg_harness(
        'pkg_install apt jq && echo "rc=0" >> "$LOG" || echo "rc=$?" >> "$LOG"'), tmp_path)
    assert r.returncode == 0, r.stderr
    assert len(calls) == 2, f"非超时失败应重试一次: {calls}"
    assert "retrying once" in log, log
    assert "rc=0" in log, log


def test_missing_index_triggers_one_bounded_update_then_install(tmp_path):
    _write_exe(tmp_path / "bin" / "apt-get",
               "#!/bin/sh\necho \"$*\" >> \"$CALLS\"\n"
               "case \"$*\" in *update*) touch \"$INDEX\"; exit 0;; esac\n"
               "if [ -f \"$INDEX\" ]; then exit 0; fi\n"
               "echo 'E: Unable to locate package jq' >&2\nexit 100\n")
    r, log, calls = _run(_pkg_harness(
        'pkg_install apt jq && echo "rc=0" >> "$LOG" || echo "rc=$?" >> "$LOG"'), tmp_path)
    assert r.returncode == 0, r.stderr
    assert len(calls) == 3, f"应依次为 install/update/install: {calls}"
    assert "install" in calls[0] and "update" in calls[1] and "install" in calls[2], calls
    assert "rc=0" in log, log


def test_persistent_failure_reports_rc_and_stderr_tail(tmp_path):
    _write_exe(tmp_path / "bin" / "apt-get",
               "#!/bin/sh\necho \"$*\" >> \"$CALLS\"\n"
               "echo 'E: Hash Sum mismatch' >&2\nexit 100\n")
    r, log, calls = _run(_pkg_harness('pkg_install apt jq || echo "rc=$?" >> "$LOG"'), tmp_path)
    assert r.returncode == 0, r.stderr
    assert len(calls) == 2, f"重试后仍失败即收敛: {calls}"
    assert "rc=100" in log, log
    assert "after retry" in log and "Hash Sum mismatch" in log, log


def test_sshpass_failure_does_not_log_installed(tmp_path):
    _write_exe(tmp_path / "bin" / "apt-get",
               "#!/bin/sh\necho 'E: Unable to fetch' >&2\nexit 100\n")
    harness = _pkg_harness(_extract_function("install_sshpass") + "\ninstall_sshpass || true\n")
    r, log, _ = _run(harness, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "sshpass installed" not in log, f"失败不得记成成功: {log}"
    assert "sshpass install failed" in log, log


def test_sshpass_only_logs_installed_after_binary_is_visible(tmp_path):
    _write_exe(tmp_path / "bin" / "apt-get",
               "#!/bin/sh\nprintf '#!/bin/sh\\nexit 0\\n' > \"$(dirname \"$0\")/sshpass\"\n"
               "chmod 755 \"$(dirname \"$0\")/sshpass\"\nexit 0\n")
    harness = _pkg_harness(_extract_function("install_sshpass") + "\ninstall_sshpass\n")
    r, log, _ = _run(harness, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "sshpass installed" in log, log


def test_bundled_static_jq_installs_and_is_usable(tmp_path):
    install_dir = tmp_path / "grape"
    _write_exe(install_dir / "jq-x86_64" / "jq",
               "#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'jq-1.7.1'; exit 0; fi\n"
               "cat >/dev/null\necho 1\n")
    # 隔离出不含 jq 的 PATH：宿主机自带真实 jq 时，若不隔离，_jq_ok 会先命中它而跳过包内兜底。
    toolbin = tmp_path / "tools"
    toolbin.mkdir()
    for name in ("cp", "chmod", "mkdir", "cat"):
        target = shutil.which(name)
        assert target, f"缺少 {name}"
        (toolbin / name).symlink_to(target)
    funcs = "\n".join(_extract_function(n) for n in
                      ("_jq_probe_py", "_jq_ok", "_bundled_jq", "_install_bundled_jq", "install_jq"))
    harness = f"""set -u
PATH={str(toolbin)!r}
log() {{ echo "$*" >> "$LOG"; }}
install_pkg() {{ return 1; }}
{funcs}
INSTALL_DIR={str(install_dir)!r}
VENV={str(install_dir / '.venv')!r}
TARGET_ARCH=x86_64
ROOT_MODE=0
install_jq || true
"""
    r, log, _ = _run(harness, tmp_path)
    assert r.returncode == 0, r.stderr
    installed = install_dir / "bin" / "jq"
    assert installed.is_file() and os.access(installed, os.X_OK), f"包内 jq 未安装: {log}"
    assert "bundled jq installed" in log, log
