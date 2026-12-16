"""Issue #7147：worker 启动期 Go 工具链探测脚本的契约用例。

覆盖三件事：
- 从 go.mod 解析 `go` 指令、从 `go version` 输出解析实际版本；
- 版本比较（含 patch 与 major.minor 等价格式）；
- 不阻断契约：实际版本低于声明 / 无 go.mod / go 不可执行时脚本都 exit 0。
"""
import importlib.util as _ilu
import os
import stat
import subprocess
import sys

import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
_SCRIPT = os.path.join(_ROOT, "scripts", "go_toolchain_probe.py")

_spec = _ilu.spec_from_file_location("go_toolchain_probe", _SCRIPT)
probe = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def _write_fake_go(tmp_path, version_output):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "go"
    fake.write_text("#!/bin/sh\necho " + version_output + "\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return str(fake)


def _run(tmp_path, go_mod, go_bin):
    out = subprocess.run(
        [sys.executable, _SCRIPT, "--dir", str(tmp_path), "--go-bin", go_bin],
        capture_output=True, text=True, timeout=30, check=False,
    )
    return out


class TestParsing:
    @pytest.mark.parametrize("text,expected", [
        ("module x\n\ngo 1.21\n", "1.21"),
        ("go 1.21.3\n", "1.21.3"),
        ("// go 1.18\n\ngo 1.22 // comment\n", "1.22"),
        ("module x\n", None),
        ("go\n", None),
    ])
    def test_parse_go_directive(self, text, expected):
        assert probe.parse_go_directive(text) == expected

    @pytest.mark.parametrize("text,expected", [
        ("go version go1.26.11 linux/arm64\n", "1.26.11"),
        ("go version go1.17.3 linux/amd64", "1.17.3"),
        ("command not found", None),
    ])
    def test_parse_go_version(self, text, expected):
        assert probe.parse_go_version(text) == expected

    @pytest.mark.parametrize("required,actual,expected", [
        ("1.21", "1.26.11", True),
        ("1.21", "1.21", True),
        ("1.21.3", "1.21.2", False),
        ("1.26", "1.17.3", False),
        ("1.21", "1.21.0", True),
    ])
    def test_version_at_least(self, required, actual, expected):
        assert probe.version_at_least(required, actual) is expected


class TestNonBlockingContract:
    def test_low_toolchain_warns_but_exits_zero(self, tmp_path):
        (tmp_path / "go.mod").write_text("module demo\n\ngo 1.21\n", encoding="utf-8")
        go_bin = _write_fake_go(tmp_path, "go version go1.17.3 linux/arm64")
        out = _run(tmp_path, "go 1.21", go_bin)
        assert out.returncode == 0, out.stderr
        for marker in ("期望", "实际", "处置建议"):
            assert marker in out.stdout
        assert "1.21" in out.stdout and "1.17.3" in out.stdout

    def test_satisfied_toolchain_has_no_warning(self, tmp_path):
        (tmp_path / "go.mod").write_text("module demo\n\ngo 1.21\n", encoding="utf-8")
        go_bin = _write_fake_go(tmp_path, "go version go1.26.11 linux/arm64")
        out = _run(tmp_path, "go 1.21", go_bin)
        assert out.returncode == 0
        assert "处置建议" not in out.stdout
        assert "1.26.11" in out.stdout

    def test_missing_go_mod_exits_zero(self, tmp_path):
        go_bin = _write_fake_go(tmp_path, "go version go1.26.11 linux/arm64")
        out = _run(tmp_path, None, go_bin)
        assert out.returncode == 0
        assert "1.26.11" in out.stdout

    def test_unusable_go_binary_exits_zero(self, tmp_path):
        (tmp_path / "go.mod").write_text("module demo\n\ngo 1.21\n", encoding="utf-8")
        out = _run(tmp_path, "go 1.21", str(tmp_path / "does-not-exist"))
        assert out.returncode == 0
        assert "无法执行 go" in out.stdout