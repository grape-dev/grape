"""Issue #4515：部署侧契约——安装器按内存推导并发（含旧默认迁移）、cgroup 上限、节点预警。"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pytest
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine.concurrency import (  # noqa: E402
    BYTES_PER_SLOT,
    MAX_CONCURRENT_CAP,
)

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SH = os.path.join(ROOT, "scripts", "install-worker.sh")
PS1 = os.path.join(ROOT, "scripts", "install-worker.ps1")
PS1_CHECK = os.path.join(ROOT, "tests", "deploy", "check_issue_4515_ps1_derive.ps1")
UNIT = os.path.join(ROOT, "deploy", "systemd", "grape-worker-server.service")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")

KIB = 1024
GIB_KIB = 1048576


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _sh_derive_block():
    """抽出安装器里的推导段（同一段代码即生产跑的代码，不另写一份实现）。"""
    text = _read(SH)
    m = re.search(r"^# >>> mc-derive:begin.*?^# <<< mc-derive:end\n", text, re.M | re.S)
    assert m, "install-worker.sh 缺少 mc-derive 段（并发推导实现）"
    return m.group(0)


def _sh_resolve(*, mem_kb=None, old_value=None, old_source=None, env_value=None):
    """在独立 shell 里跑安装器的推导段，返回「<并发> <来源>」。

    mem_kb=None 表示 meminfo 不可读（走内存未知分支）。
    """
    block = _sh_derive_block()
    with tempfile.TemporaryDirectory() as tmp:
        env_file = os.path.join(tmp, "runtime.env")
        meminfo = os.path.join(tmp, "meminfo")
        if old_value is not None:
            lines = [f"RUNTIME_MAX_CONCURRENT_TASKS={old_value}"]
            if old_source is not None:
                lines.append(f"RUNTIME_MAX_CONCURRENT_SOURCE={old_source}")
            with open(env_file, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        else:
            open(env_file, "w").close()
        if mem_kb is not None:
            with open(meminfo, "w", encoding="utf-8") as f:
                f.write(f"MemTotal:       {mem_kb} kB\nMemAvailable:   {mem_kb} kB\n")
        script = block + "\n_derive_max_concurrent\n"
        env = {k: v for k, v in os.environ.items() if k != "RUNTIME_MAX_CONCURRENT_TASKS"}
        env["ENV_FILE"] = env_file
        env["_MC_MEMINFO"] = meminfo
        if env_value is not None:
            env["RUNTIME_MAX_CONCURRENT_TASKS"] = str(env_value)
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()


class TestInstallScriptDerivation:
    @pytest.mark.parametrize("total_gib, expected", [(7.4, "4"), (8, "5"), (32, "20"), (1, "1")])
    def test_derives_from_memtotal(self, total_gib, expected):
        assert _sh_resolve(mem_kb=int(total_gib * GIB_KIB)) == f"{expected} derived"

    def test_unknown_meminfo_falls_back_to_cap(self):
        assert _sh_resolve(mem_kb=None) == f"{MAX_CONCURRENT_CAP} derived"

    def test_legacy_default_20_is_replaced_by_derivation(self):
        """旧安装器写死的 20 是旧默认，不是运维显式覆盖——升级/重装必须按内存重推。"""
        assert _sh_resolve(mem_kb=8 * GIB_KIB, old_value=20) == "5 derived"

    def test_explicit_marker_keeps_pinned_value(self):
        assert _sh_resolve(mem_kb=8 * GIB_KIB, old_value=20, old_source="explicit") == "20 explicit"

    def test_hand_edited_non_default_value_is_kept(self):
        assert _sh_resolve(mem_kb=8 * GIB_KIB, old_value=6) == "6 explicit"

    def test_env_override_wins(self):
        assert _sh_resolve(mem_kb=8 * GIB_KIB, old_value=20, env_value=3) == "3 explicit"

    def test_ps1_derivation_runs_the_same_cases(self):
        """ps1 推导段在 PowerShell 里实跑（与 shell 同一组场景）。

        ps1 无法 import 引擎模块，行为只能从真实安装脚本里抽段执行；pwsh 不可用的
        环境跳过（Windows CI job 仍会跑同一份 harness），不得用子串断言替代。
        """
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if not pwsh:
            pytest.skip("pwsh 不可用：ps1 推导行为用例由 Windows CI step 执行同一 harness")
        r = subprocess.run([pwsh, "-NoProfile", "-File", PS1_CHECK],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr


class TestDerivationConstantsMatchEngineModule:
    """安装器（shell/pwsh 无法 import 引擎模块）与引擎的槽宽/上限必须同值，漂移即变红。"""

    def test_sh_constants(self):
        text = _read(SH)
        assert f"_MC_BYTES_PER_SLOT_KB={BYTES_PER_SLOT // KIB}" in text
        assert f"_MC_LEGACY_DEFAULT={MAX_CONCURRENT_CAP}" in text

    def test_ps1_constants(self):
        text = _read(PS1)
        assert f"$LegacyMaxConcurrentDefault = {MAX_CONCURRENT_CAP}" in text
        assert f"$MaxConcurrentCap = {MAX_CONCURRENT_CAP}" in text
        assert f"{BYTES_PER_SLOT / 1024 ** 3:g}GB" in text


class TestWorkerMemoryBoundaries:
    def test_installer_unit_caps_memory_by_percentage(self):
        """安装器生成的 unit 必须带非 infinity 的 cgroup 上限，且随宿主内存伸缩。"""
        text = _read(SH)
        assert re.search(r"^MemoryAccounting=yes$", text, re.M)
        assert re.search(r"^MemoryMax=\d+%$", text, re.M)
        assert re.search(r"^MemoryHigh=\d+%$", text, re.M)

    def test_static_unit_does_not_pin_concurrency(self):
        """静态 unit 固定 20 会盖掉内存推导，等于在小内存节点上保留原缺陷。"""
        text = _read(UNIT)
        assert "RUNTIME_MAX_CONCURRENT_TASKS" not in text


class TestNodeAlerts:
    """按 yaml 规则逐条断言：改阈值/时长/严重级都必须让用例变红。"""

    @staticmethod
    def _rules():
        doc = yaml.safe_load(_read(ALERTS))
        return {rule["alert"]: rule for group in doc.get("groups", [])
                for rule in group.get("rules", []) if rule.get("alert")}

    def test_mem_available_low_rule(self):
        rule = self._rules()["GrapeNodeMemAvailableLow"]
        assert "node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes" in rule["expr"]
        assert "< 0.05" in rule["expr"]
        assert rule["for"] == "10m"
        assert rule["labels"]["severity"] == "warning"

    def test_node_exporter_scrape_slow_rule(self):
        rule = self._rules()["GrapeNodeExporterScrapeSlow"]
        assert "scrape_duration_seconds" in rule["expr"]
        assert ">= 10" in rule["expr"]
        assert rule["for"] == "5m"
        assert rule["labels"]["severity"] == "warning"