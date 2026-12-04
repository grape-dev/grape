"""Issue #5126 回归：codearts-acp 探活 impl 注册守卫 + 健康分与探活一致。

背景（线上现场 18049/18050）：
1. descriptor 声明 `probe.mode=acp_handshake` / `probe.impl=codearts_acp`，但部署
   构建未带 `probe_dispatch._ACP_IMPLS` 注册 —— descriptor 过校验、探活恒失败，
   缺口直到运行期才暴露。本组用例锁定「加载期显性报错」。
2. `health_scorer._fetch_heartbeat` 旧口径只判 `last_seen_at`：status=offline /
   探活失败但心跳新鲜 → heartbeat_alive=True → total=0 → health_score=100，
   与 probe 结果自相矛盾。本组用例锁定「不可达 → 0，在线 → 100」。
"""
import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401 先触发（绕开循环导入）
from src.domains.runtime.engine import health_scorer, probe_dispatch  # noqa: E402
from src.domains.runtime.engine.descriptor import (  # noqa: E402
    DescriptorValidationError, EngineDescriptorRegistry,
)

DESC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src",
                        "domains", "runtime", "engine", "descriptors")


def _descriptor(impl: str) -> dict:
    """构造一份完整的 acp_handshake descriptor（文件名 = canonical = fake-acp）。"""
    return {
        "canonical": "fake-acp",
        "protocol": "acp",
        "discover": {"cli": "fake-acp"},
        "display": {"name": "Fake ACP"},
        "probe": {"mode": "acp_handshake", "command": ["fake-acp"], "impl": impl},
        "capabilities": {"sandbox_installable": False},
        "usage": {"mode": "none"},
    }


def _write_descriptor(tmp_path, impl: str) -> str:
    (tmp_path / "fake-acp.json").write_text(
        json.dumps(_descriptor(impl), ensure_ascii=False), encoding="utf-8")
    return str(tmp_path)


# ===== ① descriptor 加载期 impl 注册校验 =====

class TestDescriptorImplRegistrationGuard:
    def test_unregistered_impl_rejected_at_load(self, tmp_path):
        """acp_handshake 声明了未注册的 impl → 加载期隔离该引擎并显性记录
        （复审 Required：单份坏 descriptor 不得中断整个 _load）。"""
        directory = _write_descriptor(tmp_path, "not_registered_acp")
        reg = EngineDescriptorRegistry(directory)
        assert reg.get("fake-acp") is None, "坏 descriptor 不得进入注册表"
        msg = reg.invalid.get("fake-acp", "")
        assert msg, reg.invalid
        assert "not_registered_acp" in msg, msg
        assert "fake-acp" in msg, msg
        assert "未在 probe_dispatch._ACP_IMPLS 注册" in msg, msg

    def test_bad_descriptor_does_not_kill_siblings(self, tmp_path):
        """复审 Required 验收：同一目录里一份坏 descriptor + 一份好的 →
        好的引擎照常加载可用（摘掉任一 impl 后其余 descriptor 仍加载）。"""
        (tmp_path / "fake-acp.json").write_text(
            json.dumps(_descriptor("not_registered_acp"), ensure_ascii=False),
            encoding="utf-8")
        good = _descriptor("codearts_acp")
        good["canonical"] = "good-acp"
        (tmp_path / "good-acp.json").write_text(
            json.dumps(good, ensure_ascii=False), encoding="utf-8")
        reg = EngineDescriptorRegistry(str(tmp_path))
        assert reg.get("good-acp") is not None
        assert reg.get("good-acp")["probe"]["impl"] == "codearts_acp"
        assert "fake-acp" in reg.invalid and "good-acp" not in reg.invalid

    def test_malformed_shape_is_isolated_not_fatal(self, tmp_path):
        """QA Required：JSON 合法但形状错（顶层数组 / probe 字符串）→
        隔离进 invalid，不得以 AttributeError 逃出隔离层中断整张注册表。"""
        good = _descriptor("codearts_acp")
        good["canonical"] = "good-acp"
        (tmp_path / "good-acp.json").write_text(
            json.dumps(good, ensure_ascii=False), encoding="utf-8")
        (tmp_path / "list-top.json").write_text("[]", encoding="utf-8")
        (tmp_path / "str-probe.json").write_text(
            json.dumps({**good, "canonical": "str-probe", "probe": "oops"},
                       ensure_ascii=False), encoding="utf-8")
        reg = EngineDescriptorRegistry(str(tmp_path))
        assert reg.get("good-acp") is not None, "兄弟引擎必须照常加载"
        assert set(reg.invalid) == {"list-top", "str-probe"}, reg.invalid

    def test_registered_impl_accepted_at_load(self, tmp_path):
        """impl 已注册（codearts_acp）→ 加载通过，探活分派可解析。"""
        directory = _write_descriptor(tmp_path, "codearts_acp")
        reg = EngineDescriptorRegistry(directory)
        d = reg.get("fake-acp")
        assert d is not None
        assert d["probe"]["impl"] == "codearts_acp"

    def test_shipped_codearts_acp_descriptor_impl_is_registered(self):
        """仓库内 codearts-acp descriptor 的 impl 必须常驻注册表（防部署剪枝回归）。"""
        assert "codearts_acp" in probe_dispatch._ACP_IMPLS
        reg = EngineDescriptorRegistry(DESC_DIR)
        d = reg.get("codearts-acp")
        assert d is not None
        assert d["probe"]["impl"] == "codearts_acp"

    def test_missing_impl_field_still_rejected(self, tmp_path):
        """空 impl 仍按既有口径报「须有 probe.impl」（隔离记录，不中断）。"""
        d = _descriptor("")
        d["probe"].pop("impl")
        (tmp_path / "fake-acp.json").write_text(
            json.dumps(d, ensure_ascii=False), encoding="utf-8")
        reg = EngineDescriptorRegistry(str(tmp_path))
        assert reg.get("fake-acp") is None
        assert "probe.impl" in reg.invalid.get("fake-acp", "")


# ===== ② 健康分与探活/可达性一致 =====

def _runtime_row(credential_id, status, last_seen_at, healthy, installed, probe_status):
    return (credential_id, status, last_seen_at, healthy, installed, probe_status)


def _patch_runtime_row(row):
    """patch _db/_lock，使 _fetch_heartbeat 读到给定 agent_runtimes 行。"""
    mock_db = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.fetchone.return_value = row
    mock_db.return_value.cursor.return_value = mock_cursor
    mock_lock = MagicMock()
    mock_lock.return_value.__enter__ = MagicMock()
    mock_lock.return_value.__exit__ = MagicMock(return_value=False)
    return mock_db, mock_lock


def _empty_stats():
    return {"total": 0, "failed": 0, "completed": 0,
            "consecutive_failures": 0, "last_status": ""}


class TestHealthScoreFollowsProbe:
    def test_offline_remote_fresh_last_seen_zero_score(self):
        """18049/18050 现场：远端 status=offline + last_seen 新鲜 + total=0 → 0（不再 100）。"""
        fresh = datetime.now(timezone.utc).isoformat()
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(1, "offline", fresh, 1, 1, "failed"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(18049)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0
        assert data["total_tasks"] == 0

    def test_probe_failed_while_online_and_fresh_zero_score(self):
        """status=online + 心跳新鲜但 probe_status=failed → 0（探活失败优先于心跳）。"""
        fresh = datetime.now(timezone.utc).isoformat()
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(1, "online", fresh, 1, 1, "failed"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(18050)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0

    def test_probe_fail_actual_worker_value_while_online_zero_score(self):
        """worker 实际上报 probe_status=fail（不是 failed）→ 同样 0（Issue #5126 Required）。

        这是认领侧 `_has_verified_executor` 白名单里的真实值；旧闸只匹配 failed，
        导致 status=online + healthy=1 + 心跳新鲜 + probe=fail 仍被判可达 → 100 分。
        """
        fresh = datetime.now(timezone.utc).isoformat()
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(1, "online", fresh, 1, 1, "fail"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(18054)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0

    def test_new_db_healthy_null_is_unhealthy_not_fail_open(self):
        """新库列存在但 healthy=NULL → 判不可达（不再 fail-open 归为健康；Issue #5126 Optional）。"""
        fresh = datetime.now(timezone.utc).isoformat()
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(1, "online", fresh, None, 1, "ok"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(18055)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0

    def test_online_remote_no_history_full_score(self):
        """远端 status=online + 心跳新鲜 + probe=ok + total=0 → 100（在线用例不误伤）。"""
        fresh = datetime.now(timezone.utc).isoformat()
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(1, "online", fresh, 1, 1, "ok"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            data = health_scorer._compute_and_persist(18051)
        assert data["heartbeat_alive"] is True
        assert data["health_score"] == 100

    def test_local_direct_engine_keeps_status_semantics(self):
        """本机 direct（credential_id=0）+ online → 可达（保留既有本机分支，不按心跳阈值判）。"""
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(0, "online", "2020-01-01T00:00:00+00:00", 1, 1, "ok"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock):
            assert health_scorer._fetch_heartbeat(18052) is True

    def test_local_direct_probe_failure_zero_score(self):
        """本机 direct + status=online 但 healthy=0/probe=failed → 不可达 0 分（Issue #5126 Required）。

        本地探活写侧（public.upsert_local_runtimes）无论成败都写 status=online，硬失败只落
        healthy=0 + probe_status=failed；旧本机分支只判 status → 稳定 100 分，Issue 症状在本机
        直连引擎上未闭环。
        """
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(0, "online", "2020-01-01T00:00:00+00:00", 0, 1, "failed"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            assert health_scorer._fetch_heartbeat(18056) is False
            data = health_scorer._compute_and_persist(18056)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0

    def test_local_direct_not_installed_zero_score(self):
        """本机 direct + installed=0 → 不可达 0 分（即使 status=online/healthy=1）。"""
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(0, "online", "2020-01-01T00:00:00+00:00", 1, 0, "ok"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            assert health_scorer._fetch_heartbeat(18057) is False
            data = health_scorer._compute_and_persist(18057)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0

    def test_legacy_row_without_new_columns_keeps_heartbeat_semantics(self):
        """旧库快照（3 列）→ 仍按 last_seen 心跳口径判定，不因列缺失判死。"""
        fresh = datetime.now(timezone.utc).isoformat()
        mock_db, mock_lock = _patch_runtime_row((1, "online", fresh))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock):
            assert health_scorer._fetch_heartbeat(18053) is True
