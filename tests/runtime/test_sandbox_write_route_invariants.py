"""Issue #5124 桶1：读写划线路由不变式（getsource 守卫 + 调用序列单测）。

设计口径（docs/sandbox/usp-sandbox-protocol-spec.md §4.2 / Issue 正文表）：
- 只读操作（模板扫描 / 健康检查）主控直连合法保留；
- 写操作（模板检查建箱+销毁 / kill）应走委托链，主控不得新增直连写。

本守卫「先锁不新增主控直连写」：冻结现有直连写调用点计数，新增即红；
写操作委托链批次落地后，白名单随实现收敛（计数只能减不能增）。
守卫范围仅主控路由（src/domains/mgmt/routes + src/domains/runtime/routes）：
worker（src/domains/runtime/engine/cloud_worker.py）是唯一写执行层，其
prov.create_sandbox / inst.kill() 属预期直连，不在本守卫范围内。
基线口径注释「行为冻结，与基线一致」。
kill 正则 \b(?:sandbox|_sandbox|inst|instance|adapter)\.kill\( 的口径边界：
按常见局部变量名（sandbox/_sandbox/inst/instance/adapter）匹配，不覆盖
sb.kill() / provider.kill() / _sb.kill() 等别名形态；后续批次可改为 .kill(
全匹配 + 显式豁免进程类（process/popen 等），届时同步更新本测试。
"""
from __future__ import annotations

import inspect
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import src.domains.mgmt.routes.settings as settings_routes  # noqa: E402

_WRITE_PATTERNS = {
    "create_sandbox": re.compile(r"\.create_sandbox\("),
    "_do_create": re.compile(r"\._do_create\("),
    "kill": re.compile(r"\b(?:sandbox|_sandbox|inst|instance|adapter)\.kill\("),
}

#: 主控路由直连写冻结基线（现状存量；委托链批次落地后只减不增）。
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
    """扫描主控路由源码的写操作直连调用，返回 {相对路径: {kind: count}}。"""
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
    """不得新增主控直连写调用（模板检查建箱/Kill）。"""
    problems = _write_route_drift(scan_route_writes())
    assert problems == [], "检测到新增主控直连写:\n" + "\n".join(problems)


def test_check_template_has_no_control_plane_write_sequence():
    """模板检查已 job 化（§10.23）：控制面不得再建箱/kill，旧直连函数已删除。"""
    assert not hasattr(settings_routes, "_do_check_template")
    src = inspect.getsource(settings_routes.check_sandbox_template)
    assert "submit_worker_job" in src, "模板检查未走统一 Worker job 提交"
    assert "create_sandbox(" not in src, "模板检查仍在控制面建箱"
    from src.domains.mgmt import job_submission
    assert (job_submission.job_policy("check_template").guard_error_code
            == "NO_TEMPLATE_CHECK_EXECUTOR"), "模板检查缺少无执行器 409 闸"

def test_readonly_scan_and_health_are_worker_delegated():
    """管理面 scan 固定 Worker pull（§10.23）：无 env 开关，控制面不调平台 API。"""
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
    # 只读调用不匹配写 pattern
    for pattern in _WRITE_PATTERNS.values():
        assert not pattern.search(scan_src)
        assert not pattern.search(health_src)

def test_artificial_new_write_call_is_red():
    """人为造漂移必红：新增一处主控直连 create_sandbox 必须被检出。"""
    text = "def f(provider):\n    return provider.create_sandbox(template_id='t')\n"
    found = {
        kind: len(pattern.findall(text))
        for kind, pattern in _WRITE_PATTERNS.items()
        if pattern.findall(text)
    }
    problems = _write_route_drift(
        {"src/domains/mgmt/routes/new_route.py": found})
    assert any("new_route.py" in p for p in problems), "新增主控直连写未检出"
