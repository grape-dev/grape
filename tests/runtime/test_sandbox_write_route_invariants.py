from __future__ import annotations

import inspect
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import src.domains.mgmt.routes.settings as settings_routes

_WRITE_PATTERNS = {
    "create_sandbox": re.compile(r"\.create_sandbox\("),
    "_do_create": re.compile(r"\._do_create\("),
    "kill": re.compile(r"\b(?:sandbox|_sandbox|inst|instance|adapter)\.kill\("),
}

_FROZEN_ROUTE_WRITES = {
    "src/domains/mgmt/routes/settings.py": {
        "create_sandbox": 1,
        "_do_create": 1,
        "kill": 1,
    },
}

_ROUTE_DIRS = (
    "src/domains/mgmt/routes",
    "src/domains/runtime/routes",
)


def scan_route_writes(route_dirs=_ROUTE_DIRS) -> dict[str, dict[str, int]]:
    found: dict[str, dict[str, int]] = {}
    for rel_dir in route_dirs:
        abs_dir = os.path.join(ROOT, rel_dir)
        if not os.path.isdir(abs_dir):
            continue
        for name in sorted(os.listdir(abs_dir)):
            if not name.endswith(".py"):
                continue
            path = os.path.join(abs_dir, name)
            rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
            text = open(path, encoding="utf-8").read()
            for kind, pattern in _WRITE_PATTERNS.items():
                count = len(pattern.findall(text))
                if count:
                    found.setdefault(rel, {})[kind] = count
    return found


def _write_route_drift(found: dict[str, dict[str, int]]) -> list[str]:
    problems = []
    for rel in sorted(set(found) | set(_FROZEN_ROUTE_WRITES)):
        got = found.get(rel, {})
        want = _FROZEN_ROUTE_WRITES.get(rel, {})
        for kind in sorted(set(got) | set(want)):
            if got.get(kind, 0) > want.get(kind, 0):
                problems.append(
                    f"{rel} kind={kind} count={got.get(kind, 0)} "
                    f"> frozen={want.get(kind, 0)}")
    return problems


def test_no_new_master_direct_write_calls():
    problems = _write_route_drift(scan_route_writes())
    assert problems == [], "检测到新增主控直连写:\n" + "\n".join(problems)


def test_check_template_has_no_control_plane_write_sequence():
    assert not hasattr(settings_routes, "_do_check_template")
    src = inspect.getsource(settings_routes.check_sandbox_template)
    assert "submit_worker_job" in src, "模板检查未走统一 Worker job 提交"
    assert "create_sandbox(" not in src, "模板检查仍在控制面建箱"
    from src.domains.mgmt import job_submission
    assert (job_submission.job_policy("check_template").guard_error_code
            == "NO_TEMPLATE_CHECK_EXECUTOR"), "模板检查缺少无执行器 409 闸"

def test_readonly_scan_and_health_are_worker_delegated():
    scan_src = inspect.getsource(settings_routes.scan_sandbox_templates)
    health_src = inspect.getsource(settings_routes.health_sandbox_provider)
    assert "WORKER_ONLY_MANAGEMENT" not in scan_src, "扫描不应再有 mgmt 回落开关"
    assert "list_templates(" not in scan_src, "扫描仍由主控直连平台"
    assert "submit_worker_job" in scan_src, "扫描未走统一 Worker job 提交"
    from src.domains.mgmt import job_submission
    assert job_submission.job_policy("scan").guard_error_code == "NO_SCAN_EXECUTOR", \
        "扫描缺少无执行器 409 闸"
    assert "adapter.health_check(" not in health_src, "健康检查仍由主控直连"
    assert "enqueue_sandbox_worker_job" in health_src, "健康检查未下发 Worker"
    for pattern in _WRITE_PATTERNS.values():
        assert not pattern.search(scan_src)
        assert not pattern.search(health_src)

def test_artificial_new_write_call_is_red():
    text = "def f(provider):\n    return provider.create_sandbox(template_id='t')\n"
    found = {
        kind: len(pattern.findall(text))
        for kind, pattern in _WRITE_PATTERNS.items()
        if pattern.findall(text)
    }
    problems = _write_route_drift(
        {"src/domains/mgmt/routes/new_route.py": found})
    assert any("new_route.py" in p for p in problems), "新增主控直连写未检出"
