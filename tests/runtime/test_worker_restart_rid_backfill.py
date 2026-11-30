"""worker 重启空列表 rid 回填（2026-11-27 某真机现场实证缺陷的回归）。

背景：worker 重装/重启时启动注册可能落在「模板表为空」的窗口（Registered with
empty engine list），此后模板重建且展开内容与 DB 存量行 hash 级一致 →
_refresh_templates 的增量 diff 永判「无变化」→ 永不 register → runtime_ids
永远为空 → 服务端 100s reap 判 offline（某真机实测：数十分钟量级 0 注册，
engines_detected=2 却 runtime_ids=[]，两引擎全离线）。

修复语义：
① runtime_ids 为空且模板展开非空 → 强制走一次幂等 register 拿回权威 rid，
  全部条目按「新增」回传（不得被 `- _old_names` 存量同名滤掉）；
② runtime_ids 非空时保持既有增量 diff 语义：内容零变化 → 不 register。
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest


def _tpl(name="cubesandbox-x86-64-grape-hermes-4u8g-20g", engine="hermes"):
    """平台模板行（GET /api/settings/sandbox-templates 返回形态）。"""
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
    """_refresh_templates 用函数属性当进程级缓存——用例间必须清零。"""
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
    """用 _expand_templates 自己的输出充当 DB 存量行——保证 diff 判零变化。

    这正是真机现场：模板重建后的展开与存量行（重启前已注册的全部引擎）
    hash 级一致。
    """
    return cw._expand_templates(templates)


class TestWorkerRestartRidBackfill:
    def test_empty_runtime_ids_forces_register_and_backfills_rids(self):
        """① 重启空列表 + 存量行零变化 → 必须强制 register 拿回 rid（缺陷主路径）。"""
        from src.domains.runtime.engine import cloud_worker as cw
        templates = [_tpl(), _tpl(name="cubesandbox-x86-64-grape-opencode-4u8g-20g",
                                   engine="opencode")]
        # DB 存量行与展开完全一致（diff 前置判定应为零变化——这正是缺陷现场）
        existing = _existing_rows_identical_to_expansion(cw, templates)
        assert len(existing) == 2
        client = _make_client(templates, existing)
        rid_map, deleted, all_runtimes = asyncio.run(
            cw._refresh_templates(client, {"device_name": "dev"}, runtime_ids=[]))
        # 强制注册：register 被调用且为全量 2 条
        client.register.assert_called_once()
        registered = client.register.call_args[0][0]
        assert len(registered) == 2, f"空列表必须全量重注册拿回 rid, 实际 {len(registered)}"
        # rid 全部回传（不得被 `- _old_names` 存量同名滤掉）
        assert rid_map == {existing[0]["name"]: 16, existing[1]["name"]: 17}, \
            f"rid 必须全部回填心跳列表, 实际 {rid_map}"
        assert not deleted
        assert len(all_runtimes) == 2

    def test_nonempty_runtime_ids_keeps_incremental_semantics(self):
        """② runtime_ids 非空 + 存量行零变化 → 不 register（既有增量语义不变）。"""
        from src.domains.runtime.engine import cloud_worker as cw
        templates = [_tpl()]
        existing = _existing_rows_identical_to_expansion(cw, templates)
        client = _make_client(templates, existing)
        rid_map, deleted, all_runtimes = asyncio.run(
            cw._refresh_templates(client, {"device_name": "dev"}, runtime_ids=[16]))
        client.register.assert_not_called(), "内容零变化且 rid 已在心跳列表, 不得重注册"
        assert rid_map == {} and not deleted and len(all_runtimes) == 1

    def test_unchanged_diff_without_runtime_ids_param_unchanged(self):
        """③ 旧调用形态（不传 runtime_ids）不触发强制回填——兼容只读调用方。"""
        from src.domains.runtime.engine import cloud_worker as cw
        templates = [_tpl()]
        existing = _existing_rows_identical_to_expansion(cw, templates)
        client = _make_client(templates, existing)
        rid_map, _, _ = asyncio.run(
            cw._refresh_templates(client, {"device_name": "dev"}))
        client.register.assert_not_called(), "未声明 runtime_ids 的调用不改变原语义"
        assert rid_map == {}
