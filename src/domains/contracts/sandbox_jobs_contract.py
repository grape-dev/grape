"""Sandbox job / 引擎注册表跨域契约（mgmt -> runtime 端口）。

R4 收口（feat/admin-global-worker）覆盖三组 runtime 域自有事实：

1. probe job 上下文缓存失效（``evict_probe_job_context``）——mgmt 把 worker job 置
   终态后，同进程 runtime 侧必须立刻不再认旧 lease/claim 身份；
2. 引擎注册表事实（``engine_types`` / ``has_engine_type`` / ``engine_provider_template``）
   —— ``agent_runtimes`` 与 ENGINE_REGISTRY 归 runtime 域（A11），mgmt 只读；
3. 引擎在线数与模板下线收敛（``count_online_engines_by_credential`` /
   ``admin_offline_provider_runtimes``）——写 agent_runtimes 的只有 runtime 域。

实现仍单点在 ``runtime.public``；本契约调用时懒加载，import 期零跨域依赖。
"""
from __future__ import annotations


def _rt():
    """owner 域 public 门面（调用时解析，便于测试 monkeypatch 生效）。"""
    from src.domains.runtime import public as rt

    return rt


def evict_probe_job_context(job_id: str) -> None:
    """让本进程失效某 probe job 的 60s 身份缓存（P2-5 跨域入口）。"""
    _rt().evict_probe_job_context(job_id)


def engine_types() -> list[str]:
    """云沙箱支持的引擎类型（ENGINE_REGISTRY 的键，保持注册顺序）。"""
    return _rt().engine_types()


def has_engine_type(engine_type: str) -> bool:
    """引擎类型是否已注册（严格比对，不含 "common" 兜底）。"""
    return _rt().has_engine_type(engine_type)


def engine_provider_template(runtime_id: int) -> tuple:
    """runtime_id → (provider_id, engine_type, template_id)；读不到返回空三元组。"""
    return _rt().engine_provider_template(runtime_id)


def count_online_engines_by_credential() -> dict[int, int]:
    """按凭据聚合在线引擎数（credential_id → count），吊销面板用。"""
    return _rt().count_online_engines_by_credential()


def admin_offline_provider_runtimes(provider_id: str, template_id: str, now_iso: str) -> int:
    """模板禁用时下线对应 cloud runtime（runtime 域写，mgmt 不得直写 agent_runtimes）。"""
    return _rt().admin_offline_provider_runtimes(provider_id, template_id, now_iso)