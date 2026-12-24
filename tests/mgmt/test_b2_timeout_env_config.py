"""B2：超时数值「默认值 + env 可配」的回归看护（2026-12-23）。

5 个值必须同时满足：

- env 覆盖生效（``SYSTEM_LLM_CONNECT_TIMEOUT_SEC`` / ``WORKER_SCAN_TIMEOUT_SEC`` /
  ``WORKER_KILL_TIMEOUT_SEC`` / ``SCAN_JOB_TIMEOUT_SEC`` / ``SCAN_JOB_TIMEOUT_FLOOR``）；
- 非法/空白值回落默认（沿用 ``src/kernel/env_values.env_int`` 口径，不抛异常）；
- 低于下限夹紧（0/负数不得把窗口打成 0 或误杀健康 job）；
- 默认值仍是设计文档 §10.22.13 登记的值。

解析有两条路径，分别看护：
- import 时解析：常量（``WORKER_SCAN_TIMEOUT_SEC`` 等）——供既有 import 面使用，
  用子进程验证「进程启动即生效」；
- 调用时解析：``*_timeout_sec()``——LLM 建连超时调用点用它，测试直接 monkeypatch
  env 断言，无需重载模块。
"""
from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.domains.mgmt.admin import global_workers_support as gws
from src.kernel import endpoint_guard as eg

_REPO = Path(__file__).resolve().parents[2]

_ENVS = (
    "SYSTEM_LLM_CONNECT_TIMEOUT_SEC",
    "WORKER_SCAN_TIMEOUT_SEC",
    "WORKER_KILL_TIMEOUT_SEC",
    "SCAN_JOB_TIMEOUT_SEC",
    "SCAN_JOB_TIMEOUT_FLOOR",
    "ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC",
    "ENDPOINT_GUARD_MAX_TIMEOUT_SEC",
)


@pytest.fixture(autouse=True)
def _clean_timeout_env(monkeypatch):
    for name in _ENVS:
        monkeypatch.delenv(name, raising=False)
    yield


# ── import 时解析：子进程验证「进程启动即生效」──────────────────────────────
def _import_constants(module: str, names: list[str], env: dict[str, str]) -> dict:
    code = (
        "import json, importlib\n"
        f"m = importlib.import_module({module!r})\n"
        f"print('B2JSON:' + json.dumps({{n: getattr(m, n) for n in {names!r}}}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(_REPO),
        # PYTHONSAFEPATH=1 下 `python -c` 不把 cwd 放进 sys.path，子进程必须显式
        # 注入仓库根，否则 import src.* 会 ModuleNotFoundError（门禁口径红）。
        env={**os.environ, "PYTHONPATH": str(_REPO), **env},
        capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-2000:]
    for line in proc.stdout.splitlines():
        if line.startswith("B2JSON:"):
            return json.loads(line[len("B2JSON:"):])
    raise AssertionError(f"子进程未输出常量快照: {proc.stdout[-1000:]}")


def test_worker_timeouts_are_env_configurable_at_import():
    got = _import_constants(
        "src.domains.mgmt.admin.global_workers_support",
        ["WORKER_SCAN_TIMEOUT_SEC", "WORKER_KILL_TIMEOUT_SEC",
         "SCAN_JOB_TIMEOUT_SEC_DEFAULT", "SCAN_JOB_TIMEOUT_SEC_FLOOR"],
        {"WORKER_SCAN_TIMEOUT_SEC": "45", "WORKER_KILL_TIMEOUT_SEC": "30",
         "SCAN_JOB_TIMEOUT_SEC": "900", "SCAN_JOB_TIMEOUT_FLOOR": "30"})
    assert got == {"WORKER_SCAN_TIMEOUT_SEC": 45, "WORKER_KILL_TIMEOUT_SEC": 30,
                   "SCAN_JOB_TIMEOUT_SEC_DEFAULT": 900,
                   "SCAN_JOB_TIMEOUT_SEC_FLOOR": 30}


def test_llm_timeout_is_env_configurable_at_import():
    got = _import_constants(
        "src.domains.mgmt.admin.system_llm_routes",
        ["SYSTEM_LLM_CONNECT_TIMEOUT_SEC"],
        {"SYSTEM_LLM_CONNECT_TIMEOUT_SEC": "12"})
    assert got == {"SYSTEM_LLM_CONNECT_TIMEOUT_SEC": 12}


# ── 调用时解析：默认值、覆盖、非法回落、下限夹紧 ────────────────────────────
def test_defaults_match_documented_values_when_env_unset():
    assert gws.worker_scan_timeout_sec() == 120
    assert gws.worker_kill_timeout_sec() == 120
    assert gws.scan_job_timeout_sec() == 600
    assert gws.scan_job_timeout_floor() == 60

    from src.domains.mgmt.admin import system_llm_routes as llm
    assert llm.system_llm_connect_timeout_sec() == 8
    assert eg.default_timeout_sec() == 8.0
    assert eg.max_timeout_sec() == 10.0
    assert eg.clamp_timeout(None) == 8.0
    assert eg.clamp_timeout(30) == 10.0


def test_env_override_takes_effect_at_call_time(monkeypatch):
    monkeypatch.setenv("WORKER_SCAN_TIMEOUT_SEC", "45")
    monkeypatch.setenv("WORKER_KILL_TIMEOUT_SEC", "30")
    monkeypatch.setenv("SCAN_JOB_TIMEOUT_SEC", "900")
    monkeypatch.setenv("SCAN_JOB_TIMEOUT_FLOOR", "30")
    assert gws.worker_scan_timeout_sec() == 45
    assert gws.worker_kill_timeout_sec() == 30
    assert gws.scan_job_timeout_sec() == 900
    assert gws.scan_job_timeout_floor() == 30

    from src.domains.mgmt.admin import system_llm_routes as llm
    monkeypatch.setenv("SYSTEM_LLM_CONNECT_TIMEOUT_SEC", "12")
    assert llm.system_llm_connect_timeout_sec() == 12


@pytest.mark.parametrize("bad", ["abc", "", "  ", "1.5", "None"])
def test_invalid_values_fall_back_to_defaults(monkeypatch, bad):
    for name in _ENVS:
        monkeypatch.setenv(name, bad)
    assert gws.worker_scan_timeout_sec() == 120
    assert gws.worker_kill_timeout_sec() == 120
    assert gws.scan_job_timeout_sec() == 600
    assert gws.scan_job_timeout_floor() == 60

    from src.domains.mgmt.admin import system_llm_routes as llm
    assert llm.system_llm_connect_timeout_sec() == 8


def test_values_below_floor_are_clamped(monkeypatch):
    monkeypatch.setenv("WORKER_SCAN_TIMEOUT_SEC", "0")
    monkeypatch.setenv("WORKER_KILL_TIMEOUT_SEC", "-3")
    monkeypatch.setenv("SCAN_JOB_TIMEOUT_FLOOR", "1")
    monkeypatch.setenv("SCAN_JOB_TIMEOUT_SEC", "1")
    assert gws.worker_scan_timeout_sec() == 5
    assert gws.worker_kill_timeout_sec() == 5
    assert gws.scan_job_timeout_floor() == 5
    assert gws.scan_job_timeout_sec() == 5

    from src.domains.mgmt.admin import system_llm_routes as llm
    monkeypatch.setenv("SYSTEM_LLM_CONNECT_TIMEOUT_SEC", "0")
    assert llm.system_llm_connect_timeout_sec() == 1


def test_scan_job_timeout_is_clamped_to_configured_floor(monkeypatch):
    """SCAN_JOB_TIMEOUT_SEC 低于 SCAN_JOB_TIMEOUT_FLOOR 时必须被抬到地板。"""
    monkeypatch.setenv("SCAN_JOB_TIMEOUT_FLOOR", "90")
    monkeypatch.setenv("SCAN_JOB_TIMEOUT_SEC", "30")
    assert gws.scan_job_timeout_sec() == 90


def test_endpoint_guard_timeouts_env_override(monkeypatch):
    monkeypatch.setenv("ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC", "3.5")
    monkeypatch.setenv("ENDPOINT_GUARD_MAX_TIMEOUT_SEC", "6")
    assert eg.default_timeout_sec() == 3.5
    assert eg.max_timeout_sec() == 6.0
    assert eg.clamp_timeout(None) == 3.5
    assert eg.clamp_timeout(0) == 3.5
    assert eg.clamp_timeout(99) == 6.0


def test_endpoint_guard_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC", "abc")
    monkeypatch.setenv("ENDPOINT_GUARD_MAX_TIMEOUT_SEC", "NaN")
    assert eg.default_timeout_sec() == 8.0
    assert eg.max_timeout_sec() == 10.0
    assert eg.clamp_timeout(30) == 10.0


def test_endpoint_guard_floor_clamped(monkeypatch):
    monkeypatch.setenv("ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC", "0")
    monkeypatch.setenv("ENDPOINT_GUARD_MAX_TIMEOUT_SEC", "-2")
    assert eg.default_timeout_sec() == 1.0
    assert eg.max_timeout_sec() == 1.0
    assert eg.clamp_timeout(5) == 1.0


def test_llm_call_site_uses_call_time_resolver_not_import_snapshot():
    """调用点必须走 *_timeout_sec()，否则改 env 需重启才生效（B2 可调优口径）。"""
    from src.domains.mgmt.admin import system_llm_routes as llm

    src = inspect.getsource(llm.health_check_system_llm)
    assert "system_llm_connect_timeout_sec()" in src
    assert "timeout=SYSTEM_LLM_CONNECT_TIMEOUT_SEC" not in src


def test_module_constants_remain_importable_ints():
    """常量名属于对外 import 面（facade/消费方按名 import），必须仍可读且为正整数。"""
    for name in ("WORKER_SCAN_TIMEOUT_SEC", "WORKER_KILL_TIMEOUT_SEC",
                 "SCAN_JOB_TIMEOUT_SEC_DEFAULT", "SCAN_JOB_TIMEOUT_SEC_FLOOR"):
        value = getattr(gws, name)
        assert isinstance(value, int), f"{name} 必须是 int"
        assert value > 0, f"{name} 必须为正数"