"""Issue #4158（PR #2077 合入后 DevOps 复核）：`scripts/check_f811.py` 缺工具假绿回归。

病灶：`python -m ruff` 缺模块时 `rc=1`、`stdout` 为空、`stderr=No module named ruff`；
旧实现对 `rc in (0, 1)` 放行，再用 `json.loads(proc.stdout or "[]")` 把空输出解析成
「0 处命中」，打印 `当前 0 / 基线 72` 并 `exit 0`——本地 `make lint` 因此可被绕过。
本套用例锁住三条口径：

1. 缺 ruff → 显式 FAIL（rc=1 + 可执行修复指引），不得伪装成 0 处命中；
2. `rc in (0, 1)` 但 stdout 为空 / 非 JSON / 非数组 → 显式 FAIL；
3. ruff 正常时棘轮判定不变（未超基线 rc=0，超出 rc=1 并指出新增项）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys

import pytest

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_SCRIPT = os.path.join(_REPO, "scripts", "check_f811.py")

_spec = importlib.util.spec_from_file_location("check_f811_gate", _SCRIPT)
assert _spec is not None and _spec.loader is not None
f811 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(f811)


def _fake_run(*, rc: int, stdout: str = "", stderr: str = ""):
    """替身 subprocess.run：只回放 ruff 的 (rc, stdout, stderr) 组合。"""

    def _run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

    return _run


def _hit(file: str, line: int, message: str = "Redefinition of unused `x`") -> dict:
    return {"file": file, "line": line, "code": "F811", "message": message}


class TestRuffAvailability:
    def test_availability_true_for_interpreter_module(self, monkeypatch):
        """判定必须与 `sys.executable -m ruff` 的调用解释器同源（同一 find_spec）。"""
        monkeypatch.setattr(f811, "_ruff_module_available", lambda: True)
        assert f811._ruff_available() is True

    def test_availability_true_for_path_ruff(self, monkeypatch):
        """解释器缺 module、但 PATH 上有 ruff → 可用（PATH 注入兜底，Issue #5329）。"""
        monkeypatch.setattr(f811, "_ruff_module_available", lambda: False)
        monkeypatch.setattr(f811.shutil, "which", lambda name: "/opt/venv/bin/ruff")
        assert f811._ruff_available() is True

    def test_availability_false_when_neither(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_module_available", lambda: False)
        monkeypatch.setattr(f811.shutil, "which", lambda name: None)
        assert f811._ruff_available() is False

    def test_missing_ruff_fails_loud(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: False)
        with pytest.raises(RuntimeError, match="ruff 不可用"):
            f811.collect("src")

    def test_missing_ruff_failure_keeps_repair_hint(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: False)
        with pytest.raises(RuntimeError, match=r"pip install -e '\.\[dev\]'"):
            f811.collect("src")

    def test_missing_ruff_failure_mentions_path_injection(self, monkeypatch):
        """缺依赖提示须同时给「改 PATH 注入带 ruff 的 venv」这条可操作路径。"""
        monkeypatch.setattr(f811, "_ruff_available", lambda: False)
        with pytest.raises(RuntimeError, match="PATH"):
            f811.collect("src")


class TestRuffCommandResolution:
    def test_prefers_interpreter_module(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_module_available", lambda: True)
        monkeypatch.setattr(f811.shutil, "which", lambda name: "/opt/venv/bin/ruff")
        cmd = f811._ruff_cmd("src")
        assert cmd[:3] == [sys.executable, "-m", "ruff"]
        assert cmd[-1] == "src"

    def test_falls_back_to_path_ruff(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_module_available", lambda: False)
        monkeypatch.setattr(f811.shutil, "which", lambda name: "/opt/venv/bin/ruff")
        cmd = f811._ruff_cmd("src")
        assert cmd[0] == "/opt/venv/bin/ruff"
        assert cmd[1:] == ["check", "--select", "F811", "--output-format",
                           "json", "--no-cache", "src"]

    def test_no_ruff_anywhere_raises(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_module_available", lambda: False)
        monkeypatch.setattr(f811.shutil, "which", lambda name: None)
        with pytest.raises(RuntimeError, match="ruff 不可用"):
            f811._ruff_cmd("src")

    def test_collect_uses_path_ruff_when_interpreter_lacks_module(self, monkeypatch):
        """PATH 注入场景：即使当前解释器无 ruff module，也用 PATH 上的 ruff 跑门禁。"""
        seen = {}

        def _run(cmd, **kwargs):
            seen["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(f811, "_ruff_module_available", lambda: False)
        monkeypatch.setattr(f811.shutil, "which", lambda name: "/opt/venv/bin/ruff")
        monkeypatch.setattr(f811.subprocess, "run", _run)
        assert f811.collect("src") == []
        assert seen["cmd"][0] == "/opt/venv/bin/ruff"


class TestCollectHardening:
    def test_zero_py_files_fails_closed(self, monkeypatch, tmp_path):
        """修法②：扫描根 0 个 Python 文件（空目录/拼错路径）→ 显式 FAIL。"""
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        with pytest.raises(RuntimeError, match="0 个 Python 文件"):
            f811.collect(str(tmp_path))

    def test_rc1_empty_stdout_is_not_zero_hits(self, monkeypatch):
        """事故原形：缺模块 → rc=1 + 空 stdout，旧实现解析成 0 处命中并 exit 0。"""
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(
            f811.subprocess, "run",
            _fake_run(rc=1, stdout="", stderr="No module named ruff"),
        )
        with pytest.raises(RuntimeError, match="无 JSON 输出"):
            f811.collect("src")

    def test_rc1_empty_stdout_error_quotes_stderr(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(
            f811.subprocess, "run",
            _fake_run(rc=1, stdout="  \n", stderr="No module named ruff"),
        )
        with pytest.raises(RuntimeError, match="No module named ruff"):
            f811.collect("src")

    def test_rc0_empty_stdout_fails(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(f811.subprocess, "run", _fake_run(rc=0, stdout=""))
        with pytest.raises(RuntimeError, match="无 JSON 输出"):
            f811.collect("src")

    def test_unexpected_returncode_fails(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(
            f811.subprocess, "run",
            _fake_run(rc=2, stdout="", stderr="error: unrecognized arguments"),
        )
        with pytest.raises(RuntimeError, match="rc=2"):
            f811.collect("src")

    def test_non_json_stdout_fails(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(
            f811.subprocess, "run",
            _fake_run(rc=1, stdout="error: invalid value for '--select'"),
        )
        with pytest.raises(RuntimeError, match="不是 JSON"):
            f811.collect("src")

    def test_non_array_json_fails(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(
            f811.subprocess, "run",
            _fake_run(rc=0, stdout=json.dumps({"hits": []})),
        )
        with pytest.raises(RuntimeError, match="JSON 数组"):
            f811.collect("src")

    def test_zero_hits_parsed_as_empty_list(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        monkeypatch.setattr(f811.subprocess, "run", _fake_run(rc=0, stdout="[]"))
        assert f811.collect("src") == []

    def test_flat_location_rows_parsed(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        payload = [{
            "filename": os.path.join(_REPO, "src", "api", "main.py"),
            "code": "F811",
            "message": "Redefinition of unused `x` from line 1",
            "location": {"row": 758, "column": 1},
        }]
        monkeypatch.setattr(f811.subprocess, "run",
                            _fake_run(rc=1, stdout=json.dumps(payload)))
        hits = f811.collect("src")
        assert hits == [_hit("src/api/main.py", 758,
                             "Redefinition of unused `x` from line 1")]

    def test_nested_diagnostics_rows_parsed(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: True)
        payload = [{
            "filename": os.path.join(_REPO, "src", "api", "main.py"),
            "diagnostics": [{
                "code": "F811",
                "message": "Redefinition of unused `y`",
                "location": {"row": 42, "column": 5},
            }],
        }]
        monkeypatch.setattr(f811.subprocess, "run",
                            _fake_run(rc=1, stdout=json.dumps(payload)))
        assert f811.collect("src") == [_hit("src/api/main.py", 42,
                                            "Redefinition of unused `y`")]


class TestMainVerdict:
    def _run_main(self, monkeypatch, capsys, *, hits, baseline):
        monkeypatch.setattr(sys, "argv", ["check_f811.py", "src"])
        monkeypatch.setattr(f811, "collect", lambda target: hits)
        monkeypatch.setattr(f811, "load_baseline", lambda: baseline)
        rc = f811.main()
        return rc, capsys.readouterr()

    def test_missing_ruff_returns_env_missing_exit_code(self, monkeypatch, capsys):
        def _boom(target):
            raise f811.RuffMissing("ruff 不可用（当前解释器未安装，且 PATH 上找不到 ruff）")

        monkeypatch.setattr(sys, "argv", ["check_f811.py", "src"])
        monkeypatch.setattr(f811, "collect", _boom)
        rc = f811.main()
        err = capsys.readouterr().err
        assert rc == 2
        assert "环境缺失" in err

    def test_env_missing_wording_distinguishable_from_violation(self, monkeypatch, capsys):
        """exit 2 与 exit 1 的 stderr 文案必须可区分（审查节点按文案归因环境/代码）。"""

        def _boom(target):
            raise f811.RuffMissing("ruff 不可用（当前解释器未安装，且 PATH 上找不到 ruff）")

        monkeypatch.setattr(sys, "argv", ["check_f811.py", "src"])
        monkeypatch.setattr(f811, "collect", _boom)
        f811.main()
        env_err = capsys.readouterr().err

        monkeypatch.setattr(f811, "collect", lambda t: [_hit("src/api/main.py", 758)])
        monkeypatch.setattr(f811, "load_baseline", lambda: {"total": 0, "items": []})
        f811.main()
        viol_err = capsys.readouterr().err

        assert "SKIP" in env_err and "环境缺失" in env_err
        assert "RATCHET-DRIFT" in viol_err and "需刷新基线" in viol_err
        assert "SKIP" not in viol_err

    def test_ruff_missing_is_runtimeerror_subclass(self):
        """RuffMissing 仍是 RuntimeError 子类：既有 RuntimeError 捕获契约不破。"""
        assert issubclass(f811.RuffMissing, RuntimeError)

    def test_collect_missing_ruff_raises_ruff_missing(self, monkeypatch):
        monkeypatch.setattr(f811, "_ruff_available", lambda: False)
        with pytest.raises(f811.RuffMissing, match="ruff 不可用"):
            f811.collect("src")

    def test_not_above_baseline_passes(self, monkeypatch, capsys):
        rc, out = self._run_main(monkeypatch, capsys, hits=[],
                                 baseline={"total": 0, "items": []})
        assert rc == 0
        assert "OK: F811 未新增" in out.out

    def test_decrease_reports_baseline_drift(self, monkeypatch, capsys):
        """实测低于基线 = 基线陈旧，同样要报「需刷新基线」（Issue #5177），不再只提示后放行。"""
        rc, out = self._run_main(monkeypatch, capsys, hits=[],
                                 baseline={"total": 2, "items": ["src/a.py:1", "src/a.py:9"]})
        assert rc == 1
        assert "RATCHET-DRIFT" in out.err
        assert "需刷新基线" in out.err
        assert "--update-baseline" in out.err

    def test_new_hit_fails_and_names_it(self, monkeypatch, capsys):
        rc, out = self._run_main(
            monkeypatch, capsys,
            hits=[_hit("src/api/main.py", 758)],
            baseline={"total": 0, "items": []},
        )
        assert rc == 1
        assert "src/api/main.py:758" in out.err


class TestRealInvocation:
    def test_empty_target_dir_gate_verdict_matches_tool_state(self, tmp_path):
        """真实子进程跑一遍：缺 ruff → rc=1 且提示不可用；有 ruff 但扫描根为空 →
        rc=1（fail-closed，修法②：0 个 Python 文件不得伪装成通过）。"""
        proc = subprocess.run(
            [sys.executable, _SCRIPT, str(tmp_path)],
            cwd=_REPO, capture_output=True, text=True, timeout=300,
        )
        # 探测必须与脚本实际执行同源（Issue #5329：`_ruff_available()` 认 PATH 上的
        # ruff，而 find_spec 只看本解释器 → QA 工位形态下两判定分叉、本用例恒红）。
        if not f811._ruff_available():
            assert proc.returncode == 2, proc.stdout
            assert "ruff 不可用" in proc.stderr
        else:
            # 修法②：空扫描根 fail-closed，0 个 Python 文件不得伪装成通过。
            assert proc.returncode == 1, proc.stdout
            assert "0 个 Python 文件" in proc.stderr

    def test_real_dir_with_ruff_reports_drift_against_repo_baseline(self, tmp_path):
        """真实子进程 + 真实 ruff：干净扫描根（0 命中）与仓库基线不等即报漂移（Issue #5177）。

        基线非空时「0 命中」不是「通过」而是「基线该收紧了」——正是本单要报的状态。
        """
        if not f811._ruff_available():
            pytest.skip("ruff unavailable in this interpreter/PATH")
        clean = tmp_path / "pkg"
        clean.mkdir()
        (clean / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, _SCRIPT, str(tmp_path)],
            cwd=_REPO, capture_output=True, text=True, timeout=300,
        )
        base_total = int(f811.load_baseline().get("total") or 0)
        if base_total:
            assert proc.returncode == 1, proc.stdout
            assert "RATCHET-DRIFT" in proc.stderr
            assert "实测值=0" in proc.stderr
        else:
            assert proc.returncode == 0, proc.stderr
            assert "OK: F811 未新增" in proc.stdout

    def test_real_clean_target_passes_against_matching_baseline(self, tmp_path):
        """真实子进程的正向链路：命中数与基线相等 → rc=0 并报 OK。

        清单路径由脚本自身位置决定（脚本目录的上一级 `configs/`），所以把脚本、公共模块与
        基线一起搬进临时仓库根，用与仓库基线无关的 0 命中场景走通「未新增 → 通过」。
        """
        if not f811._ruff_available():
            pytest.skip("ruff unavailable in this interpreter/PATH")
        root = tmp_path / "repo"
        (root / "scripts").mkdir(parents=True)
        for name in ("check_f811.py", "ratchet_common.py"):
            shutil.copy(os.path.join(_REPO, "scripts", name), root / "scripts" / name)
        (root / "configs").mkdir()
        (root / "configs" / "f811_baseline.json").write_text(
            json.dumps({"total": 0, "items": []}), encoding="utf-8")
        pkg = root / "pkg"
        pkg.mkdir()
        (pkg / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")

        proc = subprocess.run(
            [sys.executable, str(root / "scripts" / "check_f811.py"), str(pkg)],
            cwd=str(root), capture_output=True, text=True, timeout=300,
        )
        assert proc.returncode == 0, proc.stderr
        assert "OK: F811 未新增" in proc.stdout
