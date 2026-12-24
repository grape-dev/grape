"""Command/Registry 分派（Worker 维护型 job）：路由、未知类型、注册表自检。

锁定本次重构：``_run_worker_maintenance`` 的 if/elif 链改为集中注册表
（``_WORKER_JOB_HANDLER_DECLS`` + ``_WorkerJobHandlers``），分派只查
``job_type -> async handler(pcfg, template_ref, payload)``；未注册类型必须显式
失败（不静默降级为 probe）。

handler 内部业务语义不在本文件断言范围，由 test_cleanup_*、
test_cubesandbox.py、test_devbox_deferred_validation.py 做回归。
"""
import asyncio
import inspect
from pathlib import Path

import pytest

from src.domains.runtime.engine import cloud_worker as cw

JOB_TYPES = ("health", "scan", "observe", "cleanup",
             "check_template", "kill_sandbox", "validate_cred")


def _run(coro):
    return asyncio.run(coro)


def _mock_registry():
    """job_type -> AsyncMock 式 handler；返回 (registry, 调用记录)。"""
    calls = {}

    def _make(job_type):
        async def _handler(pcfg, template_ref, payload):
            calls[job_type] = (pcfg, template_ref, payload)
            return {"job_type": job_type}
        return _handler

    return {jt: _make(jt) for jt in JOB_TYPES}, calls


@pytest.mark.parametrize("job_type", JOB_TYPES)
def test_job_type_routes_to_its_handler(job_type):
    registry, calls = _mock_registry()
    pcfg = {"platform": "cubesandbox", "provider_id": "p-1"}
    payload = {"job_type": job_type, "sandbox_id": "sb-1"}

    result = _run(cw._dispatch_worker_job(registry, pcfg, job_type, "tpl-1", payload))

    assert result == {"job_type": job_type}
    assert calls == {job_type: (pcfg, "tpl-1", payload)}, "只应调用目标 handler 一次"


def test_unknown_job_type_fails_explicitly():
    registry, calls = _mock_registry()

    with pytest.raises(RuntimeError, match="unsupported job_type"):
        _run(cw._dispatch_worker_job(registry, {"platform": "x"}, "reinstall", "", {}))

    assert calls == {}, "未知类型不得调用任何 handler"


def test_registry_declaration_has_no_duplicate_keys():
    decls = cw._WORKER_JOB_HANDLER_DECLS
    keys = [job_type for job_type, _ in decls]
    assert len(keys) == len(set(keys)), f"重复 job_type: {keys}"
    assert set(keys) == set(JOB_TYPES)


def test_registry_builder_rejects_duplicate_declaration(monkeypatch):
    monkeypatch.setattr(cw, "_WORKER_JOB_HANDLER_DECLS",
                        (("health", "health"), ("health", "health")))
    handlers = cw._WorkerJobHandlers(client=object(), device="worker-a")

    with pytest.raises(RuntimeError, match="duplicate worker job handler"):
        cw._build_worker_job_registry(handlers)


def test_registry_builder_rejects_missing_handler(monkeypatch):
    class _OnlyHealth:
        async def health(self, pcfg, template_ref, payload):
            return {}

    monkeypatch.setattr(cw, "_WORKER_JOB_HANDLER_DECLS",
                        (("health", "health"), ("scan", "scan")))

    with pytest.raises(RuntimeError, match="worker job handler missing"):
        cw._build_worker_job_registry(_OnlyHealth())


def test_real_registry_maps_each_type_to_its_async_method():
    handlers = cw._WorkerJobHandlers(client=object(), device="worker-a")
    registry = cw._build_worker_job_registry(handlers)

    assert tuple(registry) == JOB_TYPES
    for job_type in JOB_TYPES:
        handler = registry[job_type]
        assert inspect.iscoroutinefunction(handler)
        assert list(inspect.signature(handler).parameters) == [
            "pcfg", "template_ref", "payload"]
        assert handler.__self__ is handlers
        assert handler.__name__ == job_type


def test_capability_declaration_and_registry_stay_in_sync():
    """claim 协议（能力声明）不改，但声明与注册表必须同源：probe + registry keys。"""
    from src.kernel.worker_job_contract import ALL_JOB_TYPES

    handlers = cw._WorkerJobHandlers(client=object(), device="worker-a")
    registry = cw._build_worker_job_registry(handlers)

    assert ("probe",) + tuple(registry) == cw._WORKER_JOB_CAPABILITIES
    assert tuple(cw._WORKER_JOB_CAPABILITIES) == ALL_JOB_TYPES


def test_validate_cred_still_does_worker_side_list_templates():
    """兼容：validate_cred 仍是 Worker 侧只读探活（list_templates），不走上报写。"""
    src = inspect.getsource(cw._WorkerJobHandlers.validate_cred)

    assert "adapter.list_templates" in src
    assert "sandbox_provider_report" not in src


def test_dispatch_has_no_job_type_if_chain_left():
    """架构闸：分派只查表，模块内不得再出现 ``if job_type ==`` 链。"""
    src = Path(cw.__file__).read_text(encoding="utf-8")

    assert "if job_type ==" not in src