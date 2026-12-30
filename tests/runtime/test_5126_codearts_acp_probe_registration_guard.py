import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry
from src.domains.runtime.engine import health_scorer, probe_dispatch
from src.domains.runtime.engine.descriptor import (
    DescriptorValidationError, EngineDescriptorRegistry,
)

DESC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src",
                        "domains", "runtime", "engine", "descriptors")


def _descriptor(impl: str) -> dict:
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



class TestDescriptorImplRegistrationGuard:
    def test_unregistered_impl_rejected_at_load(self, tmp_path):
        directory = _write_descriptor(tmp_path, "not_registered_acp")
        reg = EngineDescriptorRegistry(directory)
        assert reg.get("fake-acp") is None, "坏 descriptor 不得进入注册表"
        msg = reg.invalid.get("fake-acp", "")
        assert msg, reg.invalid
        assert "not_registered_acp" in msg, msg
        assert "fake-acp" in msg, msg
        assert "未在 probe_dispatch._ACP_IMPLS 注册" in msg, msg

    def test_bad_descriptor_does_not_kill_siblings(self, tmp_path):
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
        directory = _write_descriptor(tmp_path, "codearts_acp")
        reg = EngineDescriptorRegistry(directory)
        d = reg.get("fake-acp")
        assert d is not None
        assert d["probe"]["impl"] == "codearts_acp"

    def test_shipped_codearts_acp_descriptor_impl_is_registered(self):
        assert "codearts_acp" in probe_dispatch._ACP_IMPLS
        reg = EngineDescriptorRegistry(DESC_DIR)
        d = reg.get("codearts-acp")
        assert d is not None
        assert d["probe"]["impl"] == "codearts_acp"

    def test_missing_impl_field_still_rejected(self, tmp_path):
        d = _descriptor("")
        d["probe"].pop("impl")
        (tmp_path / "fake-acp.json").write_text(
            json.dumps(d, ensure_ascii=False), encoding="utf-8")
        reg = EngineDescriptorRegistry(str(tmp_path))
        assert reg.get("fake-acp") is None
        assert "probe.impl" in reg.invalid.get("fake-acp", "")



def _runtime_row(credential_id, status, last_seen_at, healthy, installed, probe_status):
    return (credential_id, status, last_seen_at, healthy, installed, probe_status)


def _patch_runtime_row(row):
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
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(0, "online", "2020-01-01T00:00:00+00:00", 1, 1, "ok"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock):
            assert health_scorer._fetch_heartbeat(18052)[0] is True

    def test_local_direct_probe_failure_zero_score(self):
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(0, "online", "2020-01-01T00:00:00+00:00", 0, 1, "failed"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            assert health_scorer._fetch_heartbeat(18056)[0] is False
            data = health_scorer._compute_and_persist(18056)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0

    def test_local_direct_not_installed_zero_score(self):
        mock_db, mock_lock = _patch_runtime_row(
            _runtime_row(0, "online", "2020-01-01T00:00:00+00:00", 1, 0, "ok"))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock), \
             patch.object(health_scorer, '_fetch_task_stats', return_value=_empty_stats()), \
             patch.object(health_scorer, '_persist_score'):
            assert health_scorer._fetch_heartbeat(18057)[0] is False
            data = health_scorer._compute_and_persist(18057)
        assert data["heartbeat_alive"] is False
        assert data["health_score"] == 0

    def test_legacy_row_without_new_columns_keeps_heartbeat_semantics(self):
        fresh = datetime.now(timezone.utc).isoformat()
        mock_db, mock_lock = _patch_runtime_row((1, "online", fresh))
        with patch.object(health_scorer, '_db', mock_db), \
             patch.object(health_scorer, '_lock', mock_lock):
            assert health_scorer._fetch_heartbeat(18053)[0] is True
