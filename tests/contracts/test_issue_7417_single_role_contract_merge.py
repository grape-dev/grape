"""Issue #7417：单容器 main:app 的 `single` 角色必须仍合并四进程契约。

deploy/Dockerfile 的单容器 CMD 是 `src.api.main:app`，托管引导以 `GRAPE_PROCESS_ROLE=single`
标识它。`single` 不是四进程 peer：若 openapi_merge 把它当 worker/event/insight 一样只出本进程
spec，Railway 单容器部署的对外契约会从「合并全集」缩成 main:app 自身，CLI 与前端读到的组/端点
随之缺失。回归钉住：`single`（及无角色）走合并，四进程角色仍只出自身 spec。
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


@pytest.mark.parametrize("role", ["", "mgmt", "single"])
def test_single_container_role_merges_peer_contracts(monkeypatch, role):
    from src.api import openapi_merge

    _install_stubs(monkeypatch)
    monkeypatch.setattr(openapi_merge, "_ROLE", role)

    merged = openapi_merge.compose_contract(object())

    assert "/own" in merged["paths"]
    assert "/peer/src.api.grape_event_server" in merged["paths"], (
        "single/无角色属于单容器全集，必须合并四进程契约")


def test_four_process_role_keeps_only_own_spec(monkeypatch):
    from src.api import openapi_merge

    _install_stubs(monkeypatch)
    monkeypatch.setattr(openapi_merge, "_ROLE", "worker")

    merged = openapi_merge.compose_contract(object())

    assert "/own" in merged["paths"]
    assert not any(p.startswith("/peer/") for p in merged["paths"]), (
        "worker 等四进程角色只出本进程 spec")