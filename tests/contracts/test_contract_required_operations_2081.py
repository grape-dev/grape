import copy
import json

import pytest

from src.api import openapi as openapi_mod


@pytest.fixture(scope="module")
def schema():
    from src.api import openapi_merge

    mp = pytest.MonkeyPatch()
    mp.setattr(openapi_merge, "_ROLE", "mgmt")
    try:
        from src.api.grape_server import app as mgmt_app

        return openapi_merge.compose_contract(mgmt_app)
    finally:
        mp.undo()


def _drop_operation(schema: dict, operation_id: str) -> dict:
    required = openapi_mod.load_required_operations()
    path, method = required[operation_id]
    broken = copy.deepcopy(schema)
    del broken["paths"][path][method]
    if not broken["paths"][path]:
        del broken["paths"][path]
    return broken


def test_full_contract_integrity_reports_no_missing_operations(schema):
    report = openapi_mod.contract_integrity(schema)
    assert report["complete"] is True
    assert report["missing_operations"] == []


@pytest.mark.parametrize("operation_id", sorted(openapi_mod.load_required_operations()))
def test_integrity_red_when_registered_operation_deleted(schema, operation_id):
    broken = _drop_operation(schema, operation_id)
    report = openapi_mod.contract_integrity(broken)
    assert report["complete"] is False, f"删除 {operation_id} 未被判降级"
    missing = {m["operationId"]: m for m in report["missing_operations"]}
    assert operation_id in missing, f"{operation_id} 不在 missing_operations 明细中"
    entry = missing[operation_id]
    path, method = openapi_mod.load_required_operations()[operation_id]
    assert (entry["path"], entry["method"]) == (path, method)


def test_degraded_error_message_names_operation_and_path(schema):
    broken = _drop_operation(schema, "knowledge_stats")
    report = openapi_mod.contract_integrity(broken)
    assert not report["complete"]
    msg = str(openapi_mod.ContractDegradedError(report))
    assert "knowledge_stats" in msg, f"错误信息缺 operationId: {msg}"
    assert "/api/knowledge/stats" in msg, f"错误信息缺 path: {msg}"
    assert "GET" in msg, f"错误信息缺 method: {msg}"



def test_registry_shrink_below_floor_is_red(tmp_path, monkeypatch):
    data = json.load(open(openapi_mod.REQUIRED_OPERATIONS_PATH, encoding="utf-8"))
    floor = openapi_mod.MIN_REQUIRED_OPERATIONS
    assert len(data["operations"]) > floor, "现网清单应高于下限（前提自检）"
    data["operations"] = data["operations"][:floor - 1]
    shrunk = tmp_path / "required_operations.json"
    shrunk.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(openapi_mod, "REQUIRED_OPERATIONS_PATH", str(shrunk))
    monkeypatch.setattr(openapi_mod, "_required_operations_cache", None)
    with pytest.raises(RuntimeError, match="floor"):
        openapi_mod.load_required_operations()
