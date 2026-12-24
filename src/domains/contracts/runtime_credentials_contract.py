"""Runtime 凭据跨域契约（mgmt -> runtime 管理台读写端口）。

R4 收口（feat/admin-global-worker）：管理台要列/改名/轮换/禁用/重置设备/吊销
runtime 凭据，凭据表归 runtime 域所有（A11），SQL 只在 ``runtime.public`` 一份。
本契约只声明端口：调用时懒加载 owner 域 public，import 期零跨域依赖。

``list_runtime_credentials`` / ``credential_scope_owner`` 同时服务看板与 executor 预检
（只读口径）；``admin_*`` 前缀者是管理台专用写原语（额度/禁用/设备绑定）。
"""
from __future__ import annotations

from typing import Any


def _rt():
    """owner 域 public 门面（调用时解析，便于测试 monkeypatch 生效）。"""
    from src.domains.runtime import public as rt

    return rt


# ── 只读事实（看板 / executor 预检 / scope 归属）──────────────────────────
def list_runtime_credentials(org_id: str = "", personal_org: bool = True) -> list[dict[str, Any]]:
    """凭据列表（不含 token_hash/明文）。非个人组织严格按 org_id 过滤。"""
    return _rt().list_runtime_credentials(org_id, personal_org)


def credential_scope_owner(cred_id) -> "tuple | None":
    """凭据可见性 (scope, owner_name)：供看板做 user scope 归属过滤。"""
    return _rt().credential_scope_owner(cred_id)


def credential_scope_owners(cred_ids) -> "dict[int, tuple]":
    """批量版 ``credential_scope_owner``：``{credential_id: (scope, owner_name)}``。

    管理台列表需要按 Provider 一次判定可见性/LLM scope；逐条读会形成 N+1。
    """
    return _rt().credential_scope_owners(cred_ids)


def admin_runtime_credential_row(cid: int) -> "dict | None":
    """管理台读取 runtime 凭据（不含 token_hash），任意拓扑走 runtime owner 连接。"""
    return _rt().admin_runtime_credential_row(cid)


# ── 管理写入（runtime 域 owner 原语，mgmt 不得直写表）─────────────────────
def admin_update_runtime_credential_name(cid: int, name: str) -> int:
    """改名（返回受影响行数）。"""
    return _rt().admin_update_runtime_credential_name(cid, name)


def admin_reissue_runtime_credential(cid: int, token_hash: str,
                                     reset_device: bool = False) -> int:
    """管理台轮换 token（可选重置 device）；返回受影响行数。"""
    return _rt().admin_reissue_runtime_credential(cid, token_hash, reset_device)


def admin_set_runtime_credential_status(cid: int, status: str) -> int:
    """置凭据状态（active/disabled）；返回受影响行数。"""
    return _rt().admin_set_runtime_credential_status(cid, status)


def admin_reset_runtime_credential_device(cid: int) -> int:
    """重置 device 绑定；返回受影响行数。"""
    return _rt().admin_reset_runtime_credential_device(cid)


def delete_runtime_credential(cid: str) -> int:
    """删除凭据行 + 清理其多仓绑定行（避免孤儿绑定）。"""
    return _rt().delete_runtime_credential(cid)