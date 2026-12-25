"""Issue #7417：单容器 main:app 的 `single` 角色必须仍合并四进程契约。

deploy/Dockerfile 的单容器 CMD 是 `src.api.main:app`，托管引导以 `GRAPE_PROCESS_ROLE=single`
标识它。`single` 不是四进程 peer：若 openapi_merge 把它当 worker/event/insight 一样只出本进程
spec，Railway 单容器部署的对外契约会从「合并全集」缩成 main:app 自身，CLI 与前端读到的组/端点
随之缺失。四进程编排把 mgmt 进程的 `GRAPE_PROCESS_ROLE` 写成 `server`，同一个合并口径必须覆盖它。
回归钉住：`server`/`single`（及无角色/`mgmt`）走合并，其余四进程角色仍只出自身 spec。
"""
from __future__ import annotations

import pytest


def _install_stubs(monkeypatch):
    from src.api import openapi, openapi_merge

    def _own(app, check_baseline=False):
        return {"openapi": "3.1.0", "info": {"version": "9.9.9"},
                "paths": {"/own": {"get": {}}}, "components": {}, "tags": []}

    monkeypatch.setattr(openapi, "custom_openapi", _own)
    monkeypatch.setattr(openapi, "legacy_only_contract_spec", lambda: {"paths": {}})
    monkeypatch.setattr(openapi, "attach_contract_meta", lambda schema: None)
    monkeypatch.setattr(
        openapi_merge, "render_peer_spec",
        lambda module: {"paths": {f"/peer/{module}": {"get": {}}}})


@pytest.mark.parametrize("role", ["", "mgmt", "server", "single"])
def test_mgmt_roles_merge_peer_contracts(monkeypatch, role):
    from src.api import openapi_merge

    _install_stubs(monkeypatch)
    monkeypatch.setattr(openapi_merge, "_ROLE", role)

    merged = openapi_merge.compose_contract(object())

    assert "/own" in merged["paths"]
    assert "/peer/src.api.grape_event_server" in merged["paths"], (
        f"{role or '无角色'} 承载 mgmt 全集，必须合并四进程契约")


@pytest.mark.parametrize("role", ["worker", "event", "insight"])
def test_four_process_role_keeps_only_own_spec(monkeypatch, role):
    from src.api import openapi_merge

    _install_stubs(monkeypatch)
    monkeypatch.setattr(openapi_merge, "_ROLE", role)

    merged = openapi_merge.compose_contract(object())

    assert "/own" in merged["paths"]
    assert not any(p.startswith("/peer/") for p in merged["paths"]), (
        f"{role} 等四进程角色只出本进程 spec")
