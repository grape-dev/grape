import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest


def _tpl(name="cubesandbox-x86-64-grape-hermes-4u8g-20g", engine="hermes"):
    return {
        "id": 3, "provider_id": "00000000-0000-0000-0000-000000000000",
        "name": name, "template_id": "tpl-test0000000000000000000000",
        "alias": name, "engines": f'["{engine}"]', "preinstalled": "{}",
        "disk_size_mb": 0, "enabled": 1, "platform": "cubesandbox",
        "provider_name": "test-platform", "scope": "global",
        "template_uid": None, "provider_uid": "",
        "description": "", "created_at": "", "updated_at": "",
    }


@pytest.fixture(autouse=True)
def _reset_refresh_cache():
    from src.domains.runtime.engine import cloud_worker as cw
    for attr in ("_last_runtimes", "_last_hash"):
        if hasattr(cw._refresh_templates, attr):
            delattr(cw._refresh_templates, attr)
    yield
    for attr in ("_last_runtimes", "_last_hash"):
        if hasattr(cw._refresh_templates, attr):
            delattr(cw._refresh_templates, attr)


def _make_client(templates, existing_rows, register_rids=(16, 17)):
    c = MagicMock()
    c.get_templates = AsyncMock(return_value=templates)
    c.get_cloud_runtimes = AsyncMock(return_value=existing_rows)
    c.register = AsyncMock(return_value=(list(register_rids), {}))
    c.last_register_invalid_ids = None
    return c


def _existing_rows_identical_to_expansion(cw, templates):
    return cw._expand_templates(templates)


class TestWorkerRestartRidBackfill:
    def test_empty_runtime_ids_forces_register_and_backfills_rids(self):
        from src.domains.runtime.engine import cloud_worker as cw
        templates = [_tpl(), _tpl(name="cubesandbox-x86-64-grape-opencode-4u8g-20g",
                                   engine="opencode")]
        existing = _existing_rows_identical_to_expansion(cw, templates)
        assert len(existing) == 2
        client = _make_client(templates, existing)
        rid_map, deleted, all_runtimes = asyncio.run(
            cw._refresh_templates(client, {"device_name": "dev"}, runtime_ids=[]))
        client.register.assert_called_once()
        registered = client.register.call_args[0][0]
        assert len(registered) == 2, f"空列表必须全量重注册拿回 rid, 实际 {len(registered)}"
        assert rid_map == {existing[0]["name"]: 16, existing[1]["name"]: 17}, \
            f"rid 必须全部回填心跳列表, 实际 {rid_map}"
        assert not deleted
        assert len(all_runtimes) == 2

    def test_nonempty_runtime_ids_keeps_incremental_semantics(self):
        from src.domains.runtime.engine import cloud_worker as cw
        templates = [_tpl()]
        existing = _existing_rows_identical_to_expansion(cw, templates)
        client = _make_client(templates, existing)
        rid_map, deleted, all_runtimes = asyncio.run(
            cw._refresh_templates(client, {"device_name": "dev"}, runtime_ids=[16]))
        client.register.assert_not_called(), "内容零变化且 rid 已在心跳列表, 不得重注册"
        assert rid_map == {} and not deleted and len(all_runtimes) == 1

    def test_unchanged_diff_without_runtime_ids_param_unchanged(self):
        from src.domains.runtime.engine import cloud_worker as cw
        templates = [_tpl()]
        existing = _existing_rows_identical_to_expansion(cw, templates)
        client = _make_client(templates, existing)
        rid_map, _, _ = asyncio.run(
            cw._refresh_templates(client, {"device_name": "dev"}))
        client.register.assert_not_called(), "未声明 runtime_ids 的调用不改变原语义"
        assert rid_map == {}
