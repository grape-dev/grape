from __future__ import annotations

import asyncio
import os
import sqlite3

import pytest

from tests.runtime.im.conftest import FakeChannel, FakeEngine


def _user(uid=1):
    return {"id": uid, "username": "tester", "auth_type": "jwt"}


class _Req:
    class client:
        host = "127.0.0.1"


@pytest.fixture()
def pref_db(tmp_path, monkeypatch):
    path = str(tmp_path / "pref.db")
    monkeypatch.setenv("DEVOPS_DB_PATH", path)
    from src.domains.runtime.im import engine_wiring
    engine_wiring._reset_backend_cache()
    engine_wiring.run_startup_migration(path)
    import src.kernel.session_manager as sm
    probe = sqlite3.connect(path, check_same_thread=False)
    probe.execute("PRAGMA busy_timeout=5000")
    from src.domains.mgmt.migrations.notify_preferences_table import ensure_notify_preferences_table
    from src.domains.mgmt.schema_ddl import _AUDIT_LOGS_DDL
    ensure_notify_preferences_table(probe)
    probe.execute(_AUDIT_LOGS_DDL)
    probe.commit()
    monkeypatch.setattr(sm, "db", probe, raising=False)
    yield path
    probe.close()
    engine_wiring._reset_backend_cache()


@pytest.fixture()
def clean_notify():
    from src.domains.runtime.im import notify as N
    N._reset_for_tests()
    yield
    N._reset_for_tests()


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def _put(uid, fields, repo_key=""):
    from src.domains.runtime.public import notify_pref_put
    return notify_pref_put(uid, fields, repo_key)


def _allow(uid, repo_key, kind):
    from src.domains.runtime.public import notify_pref_allow
    return notify_pref_allow(uid, repo_key, kind)


def test_pref_decision_matrix(pref_db):
    assert _allow(101, "gitcode:o/r", "pending_review") == (True, "default")

    _put(102, {"master": False})
    assert _allow(102, "", "task") == (False, "global")
    assert _allow(102, "gitcode:o/r", "stalled") == (False, "global")

    _put(103, {"kind_pending_review": False})
    assert _allow(103, "", "pending_review") == (False, "global")
    assert _allow(103, "", "task") == (True, "default")

    _put(104, {"master": False, "kind_task": False})
    _put(104, {"master": True, "kind_task": True}, "gitcode:o/r")
    assert _allow(104, "", "task")[0] is False
    assert _allow(104, "gitcode:o/r", "task") == (True, "repo")
    assert _allow(104, "gitcode:o/r", "stalled")[0] is True
    assert _allow(104, "gitcode:o/r", "done")[0] is True

    _put(105, {"master": True, "kind_task": False})
    _put(105, {"kind_done": False}, "gitcode:o/r")
    assert _allow(105, "gitcode:o/r", "task") == (False, "global")
    assert _allow(105, "gitcode:o/r", "done") == (False, "repo")
    assert _allow(105, "gitcode:o/r", "error")[0] is True
    assert _allow(105, "gitcode:o/r", "runtime_blocked")[0] is True


def test_notify_gates_and_stats(pref_db, clean_notify, monkeypatch, caplog):
    from src.domains.runtime.im import notify as N
    _put(201, {"master": False})
    res = _run(N.notify_user(201, "task", "x", repo_key="gitcode:o/r",
                             issue_number=1,
                             targets=[{"installation_id": "i", "channel_type": "feishu", "chat_id": "c"}],
                             engine=FakeEngine({})))
    assert res["skipped"] == "pref_off"
    assert res["sent"] == []
    assert N.stats()["skipped_pref_off"] == 1
    assert "layer=global" in caplog.text

    monkeypatch.setattr(N, "active_targets", lambda uid: [
        {"installation_id": "i", "channel_type": "feishu"}])
    assert N.enqueue_user_notify(201, "awaiting", "y", repo_key="gitcode:o/r") is False
    assert N.stats()["skipped_pref_off"] == 2
    from src.domains.runtime.im import outbox as OB
    assert OB.counts().get("pending", 0) == 0


def test_pref_lookup_failure_fails_open(pref_db, clean_notify, monkeypatch, caplog):
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.im import notify as N
    from src.domains.runtime.public import notify_pref_allow

    def _boom(*args, **kwargs):
        raise RuntimeError("pref lookup down")

    monkeypatch.setattr(mgmt_public, "notify_pref_rows_any", _boom)
    assert notify_pref_allow(203, "gitcode:o/r", "task") == (True, "default")
    assert "preference lookup failed" in caplog.text
    channel = FakeChannel()
    res = _run(N.notify_user(203, "task", "still delivered",
                             repo_key="gitcode:o/r", issue_number=3,
                             targets=[{"installation_id": "inst-1",
                                       "channel_type": "feishu",
                                       "chat_id": "oc_1"}],
                             engine=FakeEngine({"inst-1": channel}), dedupe=False))
    assert res["sent"] == ["feishu"]
    assert N.stats()["skipped_pref_off"] == 0


def test_no_preference_default_delivery_unchanged(pref_db, clean_notify):
    from src.domains.runtime.im import notify as N
    channel = FakeChannel()
    engine = FakeEngine({"inst-1": channel})
    res = _run(N.notify_user(202, "awaiting", "hello",
                             repo_key="gitcode:o/r", issue_number=2,
                             targets=[{"installation_id": "inst-1",
                                       "channel_type": "feishu",
                                       "chat_id": "oc_1"}],
                             engine=engine, dedupe=False))
    assert res["sent"] == ["feishu"]
    assert len(channel.sent) == 1
    assert N.stats()["skipped_pref_off"] == 0


def test_outbox_relay_rechecks_pref_and_marks_terminal(pref_db, clean_notify):
    from src.domains.runtime.im import notify as N, outbox as OB
    conn = sqlite3.connect(pref_db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_lease "
        "(lease_key, channel_type, installation_id, lease_owner, updated_at) "
        "VALUES ('feishu:inst-1','feishu','inst-1','owner-A','2026-11-12 00:00:00')")
    conn.commit()
    conn.close()

    _put(301, {"master": False})
    tid = OB.out_track_id(301, "task", "gitcode:o/r", 3, "feishu", "inst-1")
    OB.enqueue(out_track_id=tid, installation_id="inst-1", channel_type="feishu",
               channel_chat_id="oc_1",
               payload={"kind": "task", "text": "x", "repo_key": "gitcode:o/r",
                        "user_id": 301},
               expires_at=OB.new_expiry())
    channel = FakeChannel()
    engine = FakeEngine({"inst-1": channel}, instance_id="owner-A")
    consumer = OB.OutboxConsumer(engine, instance_id="owner-A")
    assert _run(consumer.run_once()) == 1
    assert channel.calls == 0
    row = OB.get_row(tid)
    assert row["status"] == "failed"
    assert row["last_error"] == "pref_off"
    assert row["attempt_count"] == 0
    assert N.stats()["skipped_pref_off"] == 1
    assert _run(consumer.run_once()) == 0
    assert channel.calls == 0


def test_outbox_group_row_not_gated_by_user_pref(pref_db, clean_notify):
    from src.domains.runtime.im import outbox as OB
    conn = sqlite3.connect(os.environ["DEVOPS_DB_PATH"])
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_lease "
        "(lease_key, channel_type, installation_id, lease_owner, updated_at) "
        "VALUES ('feishu:inst-2','feishu','inst-2','owner-A','2026-11-12 00:00:00')")
    conn.commit()
    conn.close()
    tid = OB.out_track_id(0, "pipeline_failed", "gitcode:o/r", 4, "feishu", "inst-2")
    OB.enqueue(out_track_id=tid, installation_id="inst-2", channel_type="feishu",
               channel_chat_id="oc_group", chat_type="group",
               payload={"kind": "pipeline_failed", "text": "x",
                        "repo_key": "gitcode:o/r", "user_id": 0},
               expires_at=OB.new_expiry())
    channel = FakeChannel()
    consumer = OB.OutboxConsumer(FakeEngine({"inst-2": channel}, instance_id="owner-A"),
                                 instance_id="owner-A")
    assert _run(consumer.run_once()) == 1
    assert channel.calls == 1
    assert OB.get_row(tid)["status"] == "sent"


def test_api_pref_roundtrip_and_unspecified_fields(pref_db):
    from src.domains.mgmt.routes import im as IM
    body = IM.NotifyPrefBody(kind_task=False)
    view = IM.im_notify_prefs_put(body, _Req(), user=_user(401))
    assert view["master"] is None
    assert view["kind_task"] is False
    assert view["kind_awaiting"] is None
    assert view["effective"]["kind_task"] is False
    assert view["effective"]["kind_awaiting"] is True

    view2 = IM.im_notify_prefs_put(IM.NotifyPrefBody(master=True), _Req(), user=_user(401))
    assert view2["master"] is True
    assert view2["kind_task"] is False
    assert view2["kind_awaiting"] is None

    cleared = IM.im_notify_prefs_put(IM.NotifyPrefBody(kind_task=None), _Req(), user=_user(401))
    assert cleared["kind_task"] is None

    repo_view = IM.im_notify_pref_repo_put("o/r", IM.NotifyPrefBody(master=False),
                                           _Req(), user=_user(401))
    assert repo_view["repo_key"] == "gitcode:o/r"
    assert repo_view["master"] is False
    assert repo_view["kind_task"] is None
    assert repo_view["effective"]["master"] is False
    assert _allow(401, "gitcode:o/r", "task")[0] is False
    assert _allow(401, "o/r", "task")[0] is False

    global_view = IM.im_notify_prefs_get(user=_user(401))
    assert [r["repo_key"] for r in global_view["repos"]] == ["gitcode:o/r"]

    bare_get = IM.im_notify_pref_repo_get("o/r", user=_user(401))
    assert bare_get["repo_key"] == "gitcode:o/r"
    assert bare_get["master"] is False

    deleted = IM.im_notify_pref_repo_delete("o/r", _Req(), user=_user(401))
    assert deleted["deleted"] is True
    assert deleted["effective"]["master"] is True


def test_bot_notify_commands(pref_db, monkeypatch):
    from unittest.mock import AsyncMock
    from src.domains.runtime.im import handler_async as H
    monkeypatch.setattr(H, "get_user_id_by_app_id", lambda *a, **k: 501)
    egress = AsyncMock()

    async def _cmd(text):
        await H.process_command_async(object(), egress, text, "oc_1", "sender",
                                      H.db, account="app", msg_id="m1")
        return egress.reply_card.call_args[0][2]

    reply = _run(_cmd("/notify off task"))
    assert "任务知会：静音" in reply
    assert _allow(501, "", "task")[0] is False

    reply = _run(_cmd("通知开启 task"))
    assert "任务知会：接收" in reply
    assert _allow(501, "", "task")[0] is True

    reply = _run(_cmd("/notify repo gitcode:o/r off pending_review"))
    assert "gitcode:o/r" in reply
    assert "待审核：静音" in reply
    assert _allow(501, "gitcode:o/r", "pending_review")[0] is False
    assert _allow(501, "", "pending_review")[0] is True

    reply = _run(_cmd("通知关全部"))
    assert "总开关：静音" in reply
    assert _allow(501, "", "done")[0] is False

    reply = _run(_cmd("通知仓库 o/r 查看"))
    assert "仓库：gitcode:o/r" in reply
    assert "待审核：静音" in reply
    reply = _run(_cmd("通知仓库 o/r"))
    assert "仓库：gitcode:o/r" in reply
    assert H._notify_pref_command("/notify-pref off task") == ""

    assert "/notify" in H._HELP_CARD
    assert "/notify repo" in H._HELP_CARD
    assert "/notify reset" in H._HELP_CARD
    from src.domains.runtime.im.engine import egress as EG
    assert "/notify" in EG._QUICK_CMD_HELP
    assert "/notify repo" in EG._QUICK_CMD_HELP


def test_bot_notify_audit_persists_and_registered(pref_db, monkeypatch):
    from unittest.mock import AsyncMock
    from src.domains.mgmt.auth.audit import EVENT_TYPES
    from src.domains.runtime.im import handler_async as H

    assert {"notify_pref_update", "notify_pref_repo_update",
            "notify_pref_repo_delete"} <= EVENT_TYPES
    monkeypatch.setattr(H, "get_user_id_by_app_id", lambda *a, **k: 601)
    egress = AsyncMock()

    async def _cmd(text):
        await H.process_command_async(object(), egress, text, "oc_1", "sender",
                                      H.db, account="app", msg_id="m1")

    _run(_cmd("/notify off task"))
    _run(_cmd("/notify repo gitcode:o/r off done"))
    _run(_cmd("/notify repo gitcode:o/r clear"))
    con = sqlite3.connect(pref_db)
    rows = con.execute(
        "SELECT event_type, detail FROM audit_logs "
        "WHERE event_type LIKE 'notify_pref_%' ORDER BY seq").fetchall()
    con.close()
    assert [r[0] for r in rows] == [
        "notify_pref_update", "notify_pref_repo_update", "notify_pref_repo_delete"]
    for _, detail in rows:
        assert '"source": "im_bot"' in (detail or "")


def test_bot_notify_audit_only_after_write_succeeds(pref_db, monkeypatch):
    from unittest.mock import AsyncMock
    from src.domains.runtime.im import handler_async as H
    from src.domains.runtime import public as RT

    monkeypatch.setattr(H, "get_user_id_by_app_id", lambda *a, **k: 602)

    def _boom(*args, **kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr(RT, "notify_pref_put", _boom)
    egress = AsyncMock()
    with pytest.raises(RuntimeError):
        _run(H.process_command_async(object(), egress, "/notify off task", "oc_1",
                                     "sender", H.db, account="app", msg_id="m1"))
    con = sqlite3.connect(pref_db)
    count = con.execute(
        "SELECT COUNT(*) FROM audit_logs WHERE user_id='602'").fetchone()[0]
    con.close()
    assert count == 0


def test_repo_pref_rejects_invalid_repo_key(pref_db):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import im as IM

    for bad in ("   ", "o", "gitcode:o/r extra", "gitcode:" + "a" * 200):
        with pytest.raises(HTTPException) as ei:
            IM.im_notify_pref_repo_put(bad, IM.NotifyPrefBody(master=False),
                                       _Req(), user=_user(402))
        assert ei.value.status_code == 400
    assert IM.im_notify_prefs_get(user=_user(402))["master"] is None


def test_repo_pref_normalizes_repo_key_variants(pref_db):
    from src.domains.mgmt.routes import im as IM

    for variant in ("gitcode:o/r/", "/o/r", "o/r/", "GitCode:o/r"):
        view = IM.im_notify_pref_repo_put(variant, IM.NotifyPrefBody(master=False),
                                          _Req(), user=_user(403))
        assert view["repo_key"] == "gitcode:o/r"
        assert _allow(403, "gitcode:o/r", "task")[0] is False

    repos = IM.im_notify_prefs_get(user=_user(403))["repos"]
    assert [r["repo_key"] for r in repos] == ["gitcode:o/r"]
    assert IM.im_notify_pref_repo_get("o/r/", user=_user(403))["master"] is False


def _load_migration_013():
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[3]
    path = root / "scripts" / "migrations" / "013_notify_preferences.py"
    spec = importlib.util.spec_from_file_location("migrations_013_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_013_idempotent_and_dual_dialect():
    module = _load_migration_013()
    conn = sqlite3.connect(":memory:")
    first = module.ensure_notify_preferences(conn)
    second = module.ensure_notify_preferences(conn)
    assert first["missing"] == [] and second["missing"] == []
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({module.TABLE})")]
    assert cols.count("repo_key") == 1
    for col in module.COLUMNS:
        assert cols.count(col) == 1
    conn.close()

    from src.kernel.mysql_compat import translate_sql
    from src.domains.mgmt.schema_ddl import _NOTIFY_PREF_DDL
    mysql_ddl = translate_sql(_NOTIFY_PREF_DDL)
    assert "CREATE TABLE IF NOT EXISTS" in mysql_ddl
    assert "grape_t_notify_pref" in mysql_ddl
    for col in module.COLUMNS:
        assert col in mysql_ddl
    assert "UNIQUE (user_id, repo_key)" in mysql_ddl
    upsert = (
        "INSERT INTO grape_t_notify_pref (user_id, repo_key, master, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT(user_id, repo_key) DO UPDATE SET master=excluded.master, "
        "updated_at=datetime('now')")
    mysql_upsert = translate_sql(upsert)
    assert "ON DUPLICATE KEY UPDATE master=VALUES(master)" in mysql_upsert
    assert "datetime(" not in mysql_upsert


def test_migration_013_columns_failure_propagates():
    module = _load_migration_013()

    class _Broken:
        def execute(self, *args, **kwargs):
            raise RuntimeError("db down")

    with pytest.raises(RuntimeError, match="db down"):
        module._columns(_Broken())


def test_pref_save_is_single_statement_upsert(pref_db, monkeypatch):
    import src.kernel.session_manager as sm
    from src.domains.mgmt import public as mgmt_public

    log: list[str] = []

    class _CursorProxy:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            log.append(sql)
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _ConnProxy:
        def __init__(self, inner):
            self._inner = inner

        def cursor(self):
            return _CursorProxy(self._inner.cursor())

        def commit(self):
            return self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    monkeypatch.setattr(sm, "db", _ConnProxy(sm.db))
    mgmt_public.notify_pref_save_any(402, "", {"master": True, "kind_task": False})
    assert len(log) == 1
    assert "ON CONFLICT(user_id, repo_key) DO UPDATE SET" in log[0]
    mgmt_public.notify_pref_save_any(402, "", {"kind_awaiting": False})
    assert len(log) == 2
    assert "ON CONFLICT(user_id, repo_key) DO UPDATE SET" in log[1]
    assert _allow(402, "", "task") == (False, "global")
    assert _allow(402, "", "awaiting") == (False, "global")
    assert _allow(402, "", "done") == (True, "default")


def test_pref_decision_metric_collectable(pref_db):
    from prometheus_client import generate_latest
    from src.domains.insight import observability

    _put(601, {"master": False})
    assert _allow(601, "", "task") == (False, "global")
    text = generate_latest(observability.registry).decode()
    assert ('grape_im_notify_pref_decisions_total'
            '{decision="denied",kind="task",layer="global"}') in text


def test_outbox_batch_prefetches_pref_once(pref_db, clean_notify, monkeypatch):
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.im import notify as N, outbox as OB

    conn = sqlite3.connect(pref_db)
    conn.execute(
        "INSERT OR REPLACE INTO grape_t_channel_lease "
        "(lease_key, channel_type, installation_id, lease_owner, updated_at) "
        "VALUES ('feishu:inst-3','feishu','inst-3','owner-A','2026-11-12 00:00:00')")
    conn.commit()
    conn.close()
    _put(302, {"master": False})
    for uid, tid in ((302, "batch-302"), (303, "batch-303")):
        OB.enqueue(out_track_id=tid, installation_id="inst-3", channel_type="feishu",
                   channel_chat_id="oc_batch",
                   payload={"kind": "task", "text": "x", "repo_key": "gitcode:o/r",
                            "user_id": uid},
                   expires_at=OB.new_expiry())
    calls = []
    original = mgmt_public.notify_pref_list_by_users_any

    def _counting(uid_list):
        calls.append(list(uid_list))
        return original(uid_list)

    def _forbidden(*args, **kwargs):
        raise AssertionError("per-row pref lookup must not run")

    monkeypatch.setattr(mgmt_public, "notify_pref_list_by_users_any", _counting)
    monkeypatch.setattr(mgmt_public, "notify_pref_rows_any", _forbidden)
    channel = FakeChannel()
    consumer = OB.OutboxConsumer(
        FakeEngine({"inst-3": channel}, instance_id="owner-A"),
        instance_id="owner-A")
    assert _run(consumer.run_once()) == 2
    assert calls == [[302, 303]]
    assert channel.calls == 1
    assert OB.get_row("batch-302")["status"] == "failed"
    assert OB.get_row("batch-302")["last_error"] == "pref_off"
    assert OB.get_row("batch-303")["status"] == "sent"
