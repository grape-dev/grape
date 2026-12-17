"""Issue #4515：部署配置断言——并发按内存推导 + 节点内存/抓取预警在位。"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SH = os.path.join(ROOT, "scripts", "install-worker.sh")
PS1 = os.path.join(ROOT, "scripts", "install-worker.ps1")
UNIT = os.path.join(ROOT, "deploy", "systemd", "grape-worker-server.service")
ALERTS = os.path.join(ROOT, "deploy", "alerts.yml")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class TestInstallScripts:
    def test_sh_derives_from_memtotal(self):
        text = _read(SH)
        assert "_derive_max_concurrent()" in text
        assert "/proc/meminfo" in text
        assert "RUNTIME_MAX_CONCURRENT_TASKS=$MAX_CONCURRENT_TASKS" in text

    def test_sh_keeps_explicit_override(self):
        text = _read(SH)
        assert "_OLD_MAX_CONCURRENT" in text
        assert 'RUNTIME_MAX_CONCURRENT_TASKS:-${_OLD_MAX_CONCURRENT' in text

    def test_ps1_derives_from_total_physical_memory(self):
        text = _read(PS1)
        assert "Win32_ComputerSystem" in text
        assert "TotalPhysicalMemory" in text
        assert "RUNTIME_MAX_CONCURRENT_TASKS=$MaxConcurrent" in text


class TestSystemdAndAlerts:
    def test_cgroup_memory_limit_present(self):
        text = _read(UNIT)
        assert re.search(r"^MemoryMax=\S+$", text, re.M), "MemoryMax 不得被移除"

    def test_node_alerts_present(self):
        text = _read(ALERTS)
        assert "alert: GrapeNodeMemAvailableLow" in text
        assert "alert: GrapeNodeExporterScrapeSlow" in text
        assert "node_memory_MemAvailable_bytes" in text
        assert "scrape_duration_seconds" in text