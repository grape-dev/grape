import json
import os

import pytest

from src.api.main import app
from src.api.openapi import custom_openapi, is_http_method, load_required_operations

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REGISTRY_PATH = os.path.join(_REPO_ROOT, "contracts", "required_operations.json")

REQUIRED_OPERATIONS = load_required_operations()

LEGACY_FIVE = {
    "tasks_complete": ("/api/tasks/complete", "post"),
    "tasks_current": ("/api/tasks/current", "get"),
    "tasks_notify": ("/api/tasks/notify", "post"),
    "a2a_handoff": ("/api/a2a", "post"),
    "a2a_status": ("/api/a2a/status", "get"),
}

_GROUP_ALIAS = {"gitrepo": "git-repo"}


@pytest.fixture(scope="module")
def schema():
    return custom_openapi(app)


def _iter_ops(s):
    for path, methods in (s.get("paths") or {}).items():
        for method, op in methods.items():
            if isinstance(op, dict) and op.get("operationId"):
                yield op["operationId"], path, method, op


def test_runbook_critical_operations_present(schema):
    seen = {oid: (path, method) for oid, path, method, _ in _iter_ops(schema)}
    missing = [oid for oid in REQUIRED_OPERATIONS if oid not in seen]
    assert not missing, (
        f"契约缺少登记清单 operationId {missing}——"
        "grape refresh 后 CLI 将缺对应命令组（#1934/#2081 断链面，"
        f"登记源 {_REGISTRY_PATH}"
    )
    for oid, (path, method) in REQUIRED_OPERATIONS.items():
        assert seen[oid] == (path, method), (
            f"{oid} 契约位置漂移：期望 {path}#{method}，实际 {seen[oid]}"
        )


def test_operationids_stay_cli_parseable(schema):
    groups = set(schema.get("x-groups") or [])
    for oid, _path, _method, _op in _iter_ops(schema):
        if oid in REQUIRED_OPERATIONS:
            parts = oid.split("_")
            assert "api_" not in oid, f"{oid} 含 CLI 过滤词 api_，命令会被静默丢弃"
            assert len(parts) >= 2, f"{oid} 缺动词段，无法生成 `grape <group> <verb>`"
            group = _GROUP_ALIAS.get(parts[0], parts[0])
            assert group in groups, (
                f"{oid} 命令组 {group} 不在契约 x-groups，CLI 不渲染该命令组"
            )


def test_contract_paths_cover_registered_operations(schema):
    paths = set((schema.get("paths") or {}).keys())
    for path, _ in REQUIRED_OPERATIONS.values():
        assert path in paths, f"契约缺路径 {path}（快照不完整，#1931/#1934 断链面）"



def test_registry_covers_legacy_five():
    for oid, expected in LEGACY_FIVE.items():
        assert oid in REQUIRED_OPERATIONS, (
            f"登记清单丢失 #1173 关键操作 {oid}——扩全量不得丢既有登记"
        )
        assert REQUIRED_OPERATIONS[oid] == expected, (
            f"{oid} 登记口径漂移：期望 {expected}，实际 {REQUIRED_OPERATIONS[oid]}"
        )


def test_registry_file_is_wellformed_and_unique():
    with open(_REGISTRY_PATH, encoding="utf-8") as f:
        data = json.load(f)
    ops = data.get("operations")
    assert isinstance(ops, list) and ops, "登记清单 operations 必须为非空列表"
    seen_oids, seen_pairs = set(), set()
    for entry in ops:
        assert set(entry) >= {"operationId", "method", "path"}, f"条目缺字段: {entry!r}"
        oid, method, path = entry["operationId"], entry["method"], entry["path"]
        assert isinstance(oid, str) and oid and not oid.startswith("api_"), f"非法 operationId: {oid!r}"
        assert is_http_method(method), f"非法 method: {method!r}"
        assert isinstance(path, str) and path.startswith("/"), f"非法 path: {path!r}"
        assert oid not in seen_oids, f"登记清单 operationId 重复定义: {oid}"
        assert (method, path) not in seen_pairs, f"登记清单 method+path 重复定义: {method} {path}"
        seen_oids.add(oid)
        seen_pairs.add((method, path))
    assert seen_oids == set(REQUIRED_OPERATIONS), "清单文件与加载器口径必须一致"
