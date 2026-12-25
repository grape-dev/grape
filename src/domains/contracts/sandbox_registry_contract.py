"""Sandbox 注册表跨域契约（runtime -> mgmt 端口）。

R4 收口（feat/admin-global-worker）：runtime 认领/建箱/回填链路要读 mgmt 域所有的
沙箱注册事实——模板就绪/失效收敛、Provider 凭据校验状态、模板回填行、安装注册表
可读性。这些表归 mgmt 域（``grape_t_sandbox_templates`` /
``grape_t_engine_template_binding`` / ``grape_t_plugin_registry`` 等），A11 要求
runtime 不直连 mgmt 库。

实现仍单点在 ``mgmt.public``；本契约调用时懒加载，import 期零跨域依赖，
与 ``contracts/sandbox_control.py``（runtime 经契约读 mgmt）同一形态。
"""
from __future__ import annotations


def _mg():
    """owner 域 public 门面（调用时解析，便于测试 monkeypatch 生效）。"""
    from src.domains.mgmt import public as mg

    return mg


def sandbox_template_ready(provider_id: str, engine_type: str = "",
                           template_id: str = "") -> tuple:
    """(ready, reason) —— 该 provider 名下的模板/绑定是否可被调度。"""
    return _mg().sandbox_template_ready(provider_id, engine_type, template_id)


def sandbox_template_unavailable(provider_id: str, template_id: str, error: str = "") -> int:
    """收敛失效模板：置 not_found/停用，并停用指向该行的绑定。返回受影响行数。"""
    return _mg().sandbox_template_unavailable(provider_id, template_id, error)


def sandbox_templates_for_backfill() -> list:
    """全量模板行 (provider_id, template_id, name)，probe 历史行回填匹配用。"""
    return _mg().sandbox_templates_for_backfill()


def sandbox_provider_validation_states(provider_ids) -> dict:
    """Provider 凭据校验状态（worker-pull 延迟校验；mgmt 单一写者）。"""
    return _mg().sandbox_provider_validation_states(provider_ids)


def plugin_registry_readable() -> bool:
    """安装注册表可读性探针：能查询即 True（空表也算可读），读不到原样抛异常。

    注册表（``grape_t_plugin_registry``）归 mgmt 域；runtime 的插件状态判定
    据此区分「已装事实未知」与「确实未装载」。
    """
    return _mg().plugin_registry_readable()