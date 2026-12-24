from __future__ import annotations

import asyncio
import json

import pytest


def _report(
    *,
    complete: bool,
    missing_groups=(),
    extra_groups=(),
    missing_operations=(),
    groups=(),
    endpoint_count: int = 401,
    baseline_endpoint_count: int = 401,
) -> dict:
    return {
        "complete": complete,
        "endpoint_count": endpoint_count,
        "baseline_endpoint_count": baseline_endpoint_count,
        "min_endpoint_count": 360,
        "groups": list(groups),
        "baseline_groups": ["plugin", "plugins", "sandbox", "tasks"],
        "missing_groups": list(missing_groups),
        "extra_groups": list(extra_groups),
        "missing_operations": list(missing_operations),
    }


def _own_spec() -> dict:
    return {
        "openapi": "3.1.0",
        "info": {"version": "9.9.9"},
        "paths": {"/api/scenes": {"get": {"operationId": "scenes_list"}}},
        "components": {"schemas": {}},
        "tags": [],
        "x-endpoint-count": 1,
        "x-groups": ["scenes"],
    }



def test_peer_render_disables_global_baseline(monkeypatch):
    from src.api import openapi_merge

    captured: dict = {}

    class _Proc:
        returncode = 0
        stdout = json.dumps(
            {"paths": {"/api/tasks/current": {"get": {"operationId": "tasks_current"}}}}
        ).encode()
        stderr = b""

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _Proc()

    monkeypatch.setattr(openapi_merge.subprocess, "run", _fake_run)
    spec = openapi_merge.render_peer_spec("src.api.grape_worker_server")

    code = captured["cmd"][2]
    assert "custom_openapi(m.app, check_baseline=False)" in code
    assert captured["cmd"][3] == "src.api.grape_worker_server"
    assert spec is not None
    assert spec["paths"]["/api/tasks/current"]["get"]["operationId"] == "tasks_current"



def test_compose_contract_merges_peers_and_legacy_then_recomputes_meta(monkeypatch):
    from src.api import openapi, openapi_merge

    own = _own_spec()
    peer = {"paths": {"/api/tasks/current": {"get": {"operationId": "tasks_current"}}}}
    legacy = {
        "paths": {
            "/api/plugins": {"get": {"operationId": "plugins_list"}},
            "/api/plugin-market/validate": {"post": {"operationId": "plugin_market_validate"}},
            "/admin/sandbox/paths": {"get": {"operationId": "sandbox_paths_list"}},
        },
        "components": {"schemas": {"PluginIn": {"type": "object"}}},
    }

    monkeypatch.setattr(openapi_merge, "_ROLE", "mgmt")
    monkeypatch.setattr(
        openapi, "custom_openapi", lambda app, check_baseline=True: json.loads(json.dumps(own)))
    monkeypatch.setattr(
        openapi_merge, "render_peer_spec",
        lambda module, timeout=120.0: json.loads(json.dumps(peer)))
    monkeypatch.setattr(
        openapi, "legacy_only_contract_spec", lambda: json.loads(json.dumps(legacy)))

    class _App:
        openapi_schema = None

    app = _App()
    merged = openapi_merge.compose_contract(app)

    assert set(merged["paths"]) == {
        "/api/scenes", "/api/tasks/current", "/api/plugins",
        "/api/plugin-market/validate", "/admin/sandbox/paths",
    }
    assert merged["x-endpoint-count"] == 5
    assert {"tasks", "plugins", "plugin", "sandbox"} <= set(merged["x-groups"])
    assert "PluginIn" in merged["components"]["schemas"]
    assert merged is app._merged_public_contract
    assert app.openapi_schema is None


def test_build_contract_runs_gate_on_merged_spec(monkeypatch):
    from src.api import openapi, openapi_merge

    merged = {
        "openapi": "3.1.0",
        "info": {"version": "9.9.9"},
        "paths": {
            "/api/scenes": {"get": {"operationId": "scenes_list"}},
            "/api/tasks/current": {"get": {"operationId": "tasks_current"}},
            "/api/plugins": {"get": {"operationId": "plugins_list"}},
        },
        "components": {"schemas": {}},
        "tags": [],
        "x-groups": ["plugin", "plugins", "scenes", "tasks"],
        "x-endpoint-count": 3,
    }
    seen: dict = {}

    def _fake_integrity(schema):
        seen["schema"] = schema
        return _report(
            complete=False, missing_groups=["sandbox"],
            missing_operations=[{"operationId": "sandbox_paths_list",
                                 "method": "get", "path": "/admin/sandbox/paths"}],
            groups=schema.get("x-groups") or [],
            endpoint_count=3,
        )

    monkeypatch.setattr(openapi_merge, "compose_contract", lambda app: json.loads(json.dumps(merged)))
    monkeypatch.setattr(openapi, "contract_integrity", _fake_integrity)

    with pytest.raises(openapi.ContractDegradedError):
        openapi_merge.build_contract(object())

    assert seen["schema"]["paths"]["/api/tasks/current"]
    assert "plugin" in seen["schema"]["x-groups"]
    assert "plugins" in seen["schema"]["x-groups"]


def test_build_contract_accepts_complete_merged_spec(monkeypatch):
    from src.api import openapi, openapi_merge

    merged = _own_spec()
    monkeypatch.setattr(openapi_merge, "compose_contract", lambda app: json.loads(json.dumps(merged)))
    monkeypatch.setattr(openapi, "contract_integrity", lambda schema: _report(complete=True, groups=["scenes"]))

    assert openapi_merge.build_contract(object())["paths"]["/api/scenes"]


def test_enforce_contract_integrity_requires_exact_endpoint_count(monkeypatch):
    from src.api import openapi

    monkeypatch.setattr(
        openapi, "contract_integrity",
        lambda schema: _report(complete=False, endpoint_count=402, baseline_endpoint_count=401,
                               groups=["scenes"]))

    with pytest.raises(openapi.ContractDegradedError):
        openapi.enforce_contract_integrity({"paths": {}})


def test_own_process_gate_tolerates_baseline_drift(monkeypatch):
    from src.api import openapi

    monkeypatch.setattr(
        openapi, "contract_integrity",
        lambda schema: _report(complete=False, endpoint_count=407,
                               baseline_endpoint_count=403, groups=["engines", "scenes"],
                               extra_groups=["engines"]))

    openapi.own_process_contract_gate({"paths": {}})


def test_own_process_gate_rejects_missing_groups(monkeypatch):
    from src.api import openapi

    monkeypatch.setattr(
        openapi, "contract_integrity",
        lambda schema: _report(complete=False, groups=["scenes"],
                               missing_groups=["tasks"]))

    with pytest.raises(openapi.ContractDegradedError):
        openapi.own_process_contract_gate({"paths": {}})



def test_dump_contract_fail_open_annotates_and_keeps_retry(monkeypatch):
    from src.api import openapi, openapi_merge
    from src.kernel import help_page_gen

    monkeypatch.setattr(openapi_merge, "_DUMPED", False)
    monkeypatch.setattr(openapi_merge, "compose_contract", lambda app: json.loads(json.dumps(_own_spec())))
    monkeypatch.setattr(openapi_merge, "_preserve_disk_only_paths", lambda schema: 0)

    written: dict = {}

    def _fake_write(schema, allow_partial=False):
        written["schema"] = json.loads(json.dumps(schema))
        written["allow_partial"] = allow_partial
        return len(schema.get("paths") or {})

    monkeypatch.setattr(help_page_gen, "write_openapi_contract", _fake_write)
    monkeypatch.setattr(
        openapi, "contract_integrity",
        lambda schema: _report(
            complete=False,
            missing_groups=["plugin", "plugins", "sandbox", "tasks"],
            missing_operations=[{"operationId": "tasks_complete", "method": "post",
                                 "path": "/api/tasks/complete"}],
            groups=["scenes"], endpoint_count=1,
        ))

    result = openapi_merge.dump_contract(object())

    assert result.complete is False
    assert result.paths == 1
    assert result.missing_groups == ("plugin", "plugins", "sandbox", "tasks")
    assert result.missing_operations == 1
    assert written["allow_partial"] is False
    assert written["schema"]["x-contract-complete"] is False
    assert written["schema"]["x-contract-missing-groups"] == ["plugin", "plugins", "sandbox", "tasks"]
    assert written["schema"]["x-contract-missing-operations"] == 1
    assert written["schema"]["x-contract-degraded-reason"].startswith("OpenAPI contract degraded")
    assert openapi_merge._DUMPED is False

    monkeypatch.setattr(openapi, "contract_integrity", lambda schema: _report(complete=True, groups=["scenes"]))
    second = openapi_merge.dump_contract(object())

    assert second.complete is True
    assert second.skipped is False
    assert written["allow_partial"] is True
    assert written["schema"]["x-contract-complete"] is True
    assert "x-contract-missing-groups" not in written["schema"]
    assert "x-contract-degraded-reason" not in written["schema"]
    assert openapi_merge._DUMPED is True

    def _boom(app):
        raise AssertionError("锁存后不应再合并")

    monkeypatch.setattr(openapi_merge, "compose_contract", _boom)
    third = openapi_merge.dump_contract(object())
    assert third.skipped is True
    assert third.complete is True
    assert third.paths == 0


def test_degraded_dump_preserve_stays_out_of_own_source_and_recovers(monkeypatch):
    from src.api import openapi, openapi_merge
    from src.kernel import help_page_gen

    monkeypatch.setattr(openapi_merge, "_DUMPED", False)
    monkeypatch.setattr(
        openapi_merge, "compose_contract",
        lambda app: json.loads(json.dumps(_own_spec())))
    monkeypatch.setattr(
        openapi_merge, "_preserve_disk_only_paths",
        lambda schema: (schema.setdefault("paths", {}).update(
            {"/api/deleted-old": {"get": {"operationId": "deleted_old"}}}) or 1))

    writes: list = []

    def _fake_write(schema, allow_partial=False):
        writes.append((json.loads(json.dumps(schema)), allow_partial))
        return len(schema.get("paths") or {})

    monkeypatch.setattr(help_page_gen, "write_openapi_contract", _fake_write)

    class _App:
        openapi_schema = None

    app = _App()
    monkeypatch.setattr(
        openapi, "contract_integrity",
        lambda schema: _report(
            complete=False, missing_groups=["tasks"],
            groups=["scenes"], endpoint_count=1, baseline_endpoint_count=1))

    first = openapi_merge.dump_contract(app)

    assert first.complete is False
    assert "/api/deleted-old" in writes[0][0]["paths"]
    assert app.openapi_schema is None
    assert openapi_merge._DUMPED is False

    monkeypatch.setattr(
        openapi, "contract_integrity",
        lambda schema: _report(complete=True, groups=["scenes"], endpoint_count=1,
                               baseline_endpoint_count=1))
    monkeypatch.setattr(openapi_merge, "_preserve_disk_only_paths", lambda schema: 0)

    second = openapi_merge.dump_contract(app)

    assert second.complete is True
    assert second.paths == second.baseline_endpoint_count == 1
    assert writes[-1][1] is True
    assert app.openapi_schema is not None
    assert "/api/deleted-old" not in app.openapi_schema["paths"]
    assert openapi_merge._DUMPED is True


def test_dump_contract_write_refused_keeps_retry(monkeypatch):
    from src.api import openapi, openapi_merge
    from src.kernel import help_page_gen

    monkeypatch.setattr(openapi_merge, "_DUMPED", False)
    monkeypatch.setattr(openapi_merge, "compose_contract", lambda app: json.loads(json.dumps(_own_spec())))
    monkeypatch.setattr(openapi, "contract_integrity", lambda schema: _report(complete=True, groups=["scenes"]))
    monkeypatch.setattr(help_page_gen, "write_openapi_contract", lambda schema, allow_partial=False: 0)

    result = openapi_merge.dump_contract(object())

    assert result.complete is False
    assert result.paths == 0
    assert openapi_merge._DUMPED is False


def test_dump_contract_with_retry_stops_on_first_complete(monkeypatch):
    from src.api import openapi_merge, server_tasks
    from src.api.openapi_merge import ContractDumpResult

    results = [
        ContractDumpResult(paths=1, complete=False, missing_groups=("tasks",),
                           endpoint_count=1, baseline_endpoint_count=401),
        ContractDumpResult(paths=401, complete=True, endpoint_count=401,
                           baseline_endpoint_count=401),
    ]
    calls: list = []

    def _fake_dump(app):
        calls.append(app)
        return results[len(calls) - 1]

    monkeypatch.setattr(openapi_merge, "dump_contract", _fake_dump)
    result = asyncio.run(server_tasks.dump_contract_with_retry(object(), attempts=3, delay=0))

    assert result is not None
    assert result.complete is True
    assert len(calls) == 2


def test_dump_contract_with_retry_is_capped(monkeypatch):
    from src.api import openapi_merge, server_tasks
    from src.api.openapi_merge import ContractDumpResult

    calls: list = []

    def _fake_dump(app):
        calls.append(app)
        if len(calls) == 1:
            raise RuntimeError("peer render boom")
        return ContractDumpResult(paths=1, complete=False, missing_groups=("tasks",))

    monkeypatch.setattr(openapi_merge, "dump_contract", _fake_dump)
    result = asyncio.run(server_tasks.dump_contract_with_retry(object(), attempts=3, delay=0))

    assert len(calls) == 3
    assert result is not None and result.complete is False
    assert result.missing_groups == ("tasks",)


def test_contract_dump_retry_env_defaults_and_caps(monkeypatch):
    from src.api import server_tasks

    monkeypatch.delenv("GRAPE_CONTRACT_DUMP_RETRY_ATTEMPTS", raising=False)
    monkeypatch.delenv("GRAPE_CONTRACT_DUMP_RETRY_DELAY_SECONDS", raising=False)
    assert server_tasks._contract_dump_retry_attempts() == 3
    assert server_tasks._contract_dump_retry_delay_seconds() == 20.0

    monkeypatch.setenv("GRAPE_CONTRACT_DUMP_RETRY_ATTEMPTS", "0")
    monkeypatch.setenv("GRAPE_CONTRACT_DUMP_RETRY_DELAY_SECONDS", "not-a-number")
    assert server_tasks._contract_dump_retry_attempts() == 1
    assert server_tasks._contract_dump_retry_delay_seconds() == 20.0



def test_legacy_only_contract_spec_provides_plugin_groups():
    from src.api.openapi import contract_command_groups, legacy_only_contract_spec

    spec = legacy_only_contract_spec()
    groups = contract_command_groups(spec)

    assert {"plugin", "plugins", "sandbox"} <= groups
    assert len(spec["paths"]) >= 25
    for ops in spec["paths"].values():
        for op in ops.values():
            assert op.get("security"), "并入契约的每条操作都必须带 security（对外口径）"
