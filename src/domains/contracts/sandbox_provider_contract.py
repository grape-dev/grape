"""Sandbox provider / cloud 台账跨域契约（mgmt -> runtime 的唯一端口）。

R4 收口（feat/admin-global-worker）：mgmt 管理台需要读 Provider 容量、云沙箱台账、
平台能力与 kill 收敛原语，但这些事实归 runtime 域所有（A11：只由归属域持有连接与 SQL）。
因此本模块只声明**跨域端口**，实现仍在 ``runtime.public``（owner 域单一实现）：

- 调用时懒加载 ``src.domains.runtime.public``，import 期不建立任何 domain 依赖，
  避免 mgmt <-> runtime 的模块级环，也保证分库/分进程拓扑下 import 图不含跨域边；
- mgmt 侧只 import 本契约（check-arch R4 不计 contracts -> 任何域）；
- 不做 SQL、不复制实现、不缓存：语义与 owner 原语逐字一致。

与 ``contracts/sandbox_control.py``（runtime -> mgmt 方向）配对：那份契约的
drop-in wrapper 同样在调用时懒加载 owner 域 public。
"""
from __future__ import annotations

from typing import Any


def _rt():
    """owner 域 public 门面（调用时解析，便于测试 monkeypatch 生效）。"""
    from src.domains.runtime import public as rt

    return rt


def sandbox_provider_capacity_snapshot(provider_ids=None) -> list[dict]:
    """provider 容量快照 ``[{provider_id, platform, max, active, at_capacity}]``。"""
    return _rt().sandbox_provider_capacity_snapshot(provider_ids)


def cloud_sandboxes_capacity_count(provider_ids, exclude_task_ids=()) -> int:
    """认领容量口径：台账活跃 + 在途认领占位。"""
    return _rt().cloud_sandboxes_capacity_count(provider_ids, exclude_task_ids)


def cloud_sandboxes_capacity_counts(provider_ids) -> dict:
    """批量容量口径同 ``cloud_sandboxes_capacity_count``：``{provider_id: active}``。"""
    return _rt().cloud_sandboxes_capacity_counts(provider_ids)


def cloud_sandboxes_for_provider(provider_id: str, page: int = 1, page_size: int = 20,
                                 state: str = "", q: str = "") -> dict:
    """Admin 全局 Worker 详情：分页列出某 Provider 的沙箱台账（runtime 单源，只读）。"""
    return _rt().cloud_sandboxes_for_provider(
        provider_id, page=page, page_size=page_size, state=state, q=q)


def cloud_sandbox_kill_target(sandbox_id: str) -> dict[str, Any] | None:
    """Admin kill 前置只读：按 sandbox_id 取 runtime 台账行（不存在 → None）。"""
    return _rt().cloud_sandbox_kill_target(sandbox_id)


def converge_admin_sandbox_kill(sandbox_id: str, *, actor: str = "",
                                reason: str = "admin_killed") -> dict[str, Any]:
    """管理员杀箱成功后的控制面收敛（runtime 自有库，幂等）。"""
    return _rt().converge_admin_sandbox_kill(sandbox_id, actor=actor, reason=reason)


def get_cloud_registry() -> dict:
    """云沙箱平台 → Provider 类映射。"""
    return _rt().get_cloud_registry()


def validate_sandbox_provider_extra_config(platform: str, extra) -> dict:
    """按平台 adapter 的 ui_schema 校验 extra_config（纯声明校验）。"""
    return _rt().validate_sandbox_provider_extra_config(platform, extra)


def sandbox_platform_supports(platform: str, capability: str) -> bool:
    """平台是否实现某能力（只读 hasattr，不触网络）。"""
    return _rt().sandbox_platform_supports(platform, capability)