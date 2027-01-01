import os
import sys
import asyncio

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

# 飞书 IM 依赖属可选 extra（`pip install 'grape[im]'`），而 requirements-local.txt
# 按设计「不含 OBS/MySQL/飞书」。缺包时模块级 `from ... import feishu_async` 会在
# **收集期**抛 ModuleNotFoundError，pytest 把整轮标记为 Interrupted——一个缺包会让
# tests/mgmt + tests/api 的一万多条用例一条都不执行。这里先跳过，避免波及无辜。
pytest.importorskip("lark_oapi", reason="飞书 IM 属可选 extra（grape[im]），未安装时跳过")

from src.api.db_setup import init_database
from src.domains.runtime.im import bot_lease as bl
from src.domains.runtime.im import feishu_async as fa
from src.kernel.session_manager import db, db_lock


def setup_module():
    init_database()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_im_instance")
        c.execute("DELETE FROM grape_t_channel_lease WHERE lease_key LIKE '%imtest-%'")
        c.execute("DELETE FROM grape_t_channel_installation WHERE id LIKE 'imtest-%'")
        db.commit()


class TestImRing:

    @staticmethod
    def _ring(instances):
        from src.domains.runtime.im.engine.hashring import build_ring
        return build_ring(instances)

    @staticmethod
    def _owner(ring, key):
        from src.domains.runtime.im.engine.hashring import owner
        return owner(ring, key)

    def test_deterministic_and_sticky(self):
        bots = ["cli_a1", "cli_b2", "cli_c3", "cli_d4", "cli_e5", "cli_f6"]
        ring = self._ring(["inst-a", "inst-b", "inst-c"])
        first = {b: self._owner(ring, b) for b in bots}
        assert first == {b: self._owner(ring, b) for b in bots}
        assert set(first.values()) <= {"inst-a", "inst-b", "inst-c"}
        assert len(set(first.values())) >= 2

    def test_minimal_migration_on_join(self):
        bots = [f"cli_t{i}" for i in range(200)]
        ring_a = self._ring(["a", "b", "c"])
        ring_b = self._ring(["a", "b", "c", "d"])
        moved = sum(1 for b in bots if self._owner(ring_a, b) != self._owner(ring_b, b))
        assert 0 < moved < 120

    def test_empty_ring_owner_empty(self):
        assert self._owner([], "x") == ""


class TestLeaseTakeoverProtection:
    def _bot(self, key="feishu:imtest-1", expires_sql=None, owner=""):
        installation_id = key.split(":", 1)[-1]
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO grape_t_channel_installation (id, channel_type, scope, status) "
                "VALUES (?, 'feishu', 'user', 'active')", (installation_id,))
            c.execute("DELETE FROM grape_t_channel_lease WHERE lease_key=?", (key,))
            if expires_sql:
                c.execute(
                    f"INSERT INTO grape_t_channel_lease (lease_key, channel_type, installation_id, "
                    f"lease_token, lease_expires_at, lease_owner) "
                    f"VALUES (?, 'feishu', ?, 'tok', {expires_sql}, NULLIF(?,''))",
                    (key, installation_id, owner),
                )
            else:
                c.execute(
                    "INSERT INTO grape_t_channel_lease (lease_key, channel_type, installation_id, lease_token) "
                    "VALUES (?, 'feishu', ?, 'tok')",
                    (key, installation_id),
                )
            db.commit()

    def _alive(self, inst, age_before_s=0):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_im_instance WHERE instance_id=?", (inst,))
            c.execute(
                "INSERT INTO grape_im_instance (instance_id, hostname, ip, last_heartbeat) "
                "VALUES (?, 'h', '', datetime('now', ?))",
                (inst, f"-{age_before_s} seconds"),
            )
            db.commit()

    def test_owner_alive_recent_expiry_not_stolen(self):
        self._bot(expires_sql="datetime('now','-20 seconds')", owner="instB")
        self._alive("instB", age_before_s=5)
        c = bl.BotLeaseStore(instance_id="instC")
        assert c.try_acquire("feishu:imtest-1", steal_after=60, instance_timeout=45) is None

    def test_owner_alive_past_steal_window_forced(self):
        self._bot(expires_sql="datetime('now','-200 seconds')", owner="instB")
        self._alive("instB", age_before_s=5)
        c = bl.BotLeaseStore(instance_id="instC")
        tok = c.try_acquire("feishu:imtest-1", steal_after=60, instance_timeout=45)
        assert tok

    def test_owner_dead_stolen(self):
        self._bot(expires_sql="datetime('now','-120 seconds')", owner="instB")
        self._alive("instB", age_before_s=300)
        c = bl.BotLeaseStore(instance_id="instC")
        assert c.try_acquire("feishu:imtest-1", steal_after=60, instance_timeout=45)

    def test_heartbeat_and_active_instances(self):
        self._alive("imtest-heart", age_before_s=5)
        store = bl.BotLeaseStore(instance_id="imtest-heart")
        actives = store.list_active_instances(timeout=45)
        assert "imtest-heart" in actives
        assert store.is_owner_alive("imtest-heart", timeout=45) is True
        _clean()
        assert "imtest-heart" not in store.list_active_instances(timeout=45)


class TestHeartbeatFutureGuard:

    def _hb_at(self, inst, ts_str):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_im_instance WHERE instance_id=?", (inst,))
            c.execute(
                "INSERT INTO grape_im_instance (instance_id, hostname, ip, last_heartbeat) "
                "VALUES (?, 'h', '', ?)", (inst, ts_str))
            db.commit()

    def test_future_heartbeat_not_treated_as_alive(self):
        from datetime import datetime, timedelta, timezone
        future = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=8)) \
            .strftime("%Y-%m-%d %H:%M:%S")
        self._hb_at("imtest-future", future)
        store = bl.BotLeaseStore(instance_id="imtest-me")
        assert "imtest-future" not in store.list_active_instances(timeout=45)
        assert store.is_owner_alive("imtest-future", timeout=45) is False
        _clean()

    def test_small_clock_skew_still_alive(self):
        from datetime import datetime, timedelta, timezone
        skewed = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=30)) \
            .strftime("%Y-%m-%d %H:%M:%S")
        self._hb_at("imtest-skew", skewed)
        store = bl.BotLeaseStore(instance_id="imtest-me")
        assert "imtest-skew" in store.list_active_instances(timeout=45)
        assert store.is_owner_alive("imtest-skew", timeout=45) is True
        _clean()

    def test_purge_stale_instances_keeps_fresh(self):
        from datetime import datetime, timedelta, timezone
        old = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=48)) \
            .strftime("%Y-%m-%d %H:%M:%S")
        fresh = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)) \
            .strftime("%Y-%m-%d %H:%M:%S")
        self._hb_at("imtest-old", old)
        self._hb_at("imtest-fresh", fresh)
        n = bl.purge_stale_instances(older_than_hours=24)
        assert n >= 1
        with db_lock:
            ids = [r[0] for r in db.cursor().execute(
                "SELECT instance_id FROM grape_im_instance").fetchall()]
        assert "imtest-old" not in ids and "imtest-fresh" in ids
        _clean()


class TestNotifyObservability:
    def test_resolve_miss_reasons(self):
        from src.domains.runtime import issues_center as ic
        assert ic._resolve_user_chat_bot(None, 1) is None
        class _Bm:
            def get_all_bots(self):
                return {}
        assert ic._resolve_user_chat_bot(_Bm(), 999999) is None

    def test_resolve_bot_not_in_memory(self):
        from src.domains.runtime import issues_center as ic
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM chat_agent_session WHERE user_id=91001")
            db.commit()
        class _Bm:
            def get_all_bots(self):
                return {}
        assert ic._resolve_user_chat_bot(_Bm(), 91001) is None

    def test_pending_review_notify_skip_no_ctx_counter(self):
        import asyncio as _a
        from src.domains.runtime import issues_center as ic
        ic._IM_NOTIFY_COUNTERS.clear()
        _a.run(ic._run_pending_review_notify(None, None, 1, "", "", "审核点", "ref",
                                             "gitcode:org/test", 1, {}))
        counts = ic.get_im_notify_counters()
        assert counts.get("attempted") == 1
        assert counts.get("skipped_no_ctx") == 1

    def test_pending_review_notify_send_ok_counter(self):
        import asyncio as _a
        from unittest.mock import AsyncMock
        from src.domains.runtime import issues_center as ic
        ic._IM_NOTIFY_COUNTERS.clear()
        ctx = type("Ctx", (), {"name": "chat_bot_cli_x"})()
        api = AsyncMock()
        api.send_card_to_user = AsyncMock(return_value="mid")
        _a.run(ic._run_pending_review_notify(ctx, api, 1, "", "ou_1", "审核点", "",
                                             "gitcode:org/test", 1, {}))
        counts = ic.get_im_notify_counters()
        assert counts.get("sent_ok") == 1
        assert counts.get("skipped_no_ctx", 0) == 0
        api.send_card_to_user.assert_awaited_once()


class TestHeartbeat:

    def _heartbeat(self):
        bl.BotLeaseStore(instance_id="hb-inst").heartbeat(hostname="h", ip="")

    def test_heartbeat_writes_instance(self):
        _clean()
        try:
            self._heartbeat()
            with db_lock:
                rows = db.cursor().execute(
                    "SELECT instance_id, hostname, im_enabled, last_heartbeat "
                    "FROM grape_im_instance WHERE instance_id='hb-inst'").fetchall()
            assert len(rows) == 1
            assert rows[0][0] == "hb-inst" and rows[0][1] == "h"
            assert rows[0][2] == 1
            assert rows[0][3]
        finally:
            _clean()

    def test_heartbeat_idempotent_no_duplicate_row(self):
        _clean()
        try:
            self._heartbeat()
            self._heartbeat()
            with db_lock:
                rows = db.cursor().execute(
                    "SELECT instance_id FROM grape_im_instance WHERE instance_id='hb-inst'").fetchall()
            assert len(rows) == 1
        finally:
            _clean()

    def test_list_active_instances_returns_heartbeated(self):
        _clean()
        try:
            self._heartbeat()
            actives = bl.BotLeaseStore(instance_id="x").list_active_instances(timeout=45)
            assert "hb-inst" in actives
        finally:
            _clean()

    def test_owner_alive_true_after_heartbeat(self):
        _clean()
        try:
            self._heartbeat()
            assert bl.BotLeaseStore(instance_id="x").is_owner_alive("hb-inst", timeout=45) is True
        finally:
            _clean()

    def test_owner_alive_false_when_no_heartbeat(self):
        _clean()
        try:
            store = bl.BotLeaseStore(instance_id="x")
            assert store.is_owner_alive("never-heartbeat", timeout=45) is False
        finally:
            _clean()