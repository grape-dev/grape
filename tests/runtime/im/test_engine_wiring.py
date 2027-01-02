import asyncio
import importlib.util
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from src.domains.runtime.im.channel.channel import CancelContext, ChannelConfig
from src.domains.runtime.im.channel.message import InboundMessage, Source
from src.domains.runtime.im.channel.registry import ChannelRegistry
from src.domains.runtime.im.channel.types import ChatType, MsgType, Scope, Type
from src.domains.runtime.im import engine_wiring
from src.domains.runtime.im.engine_wiring import (
    ImEngine, SqliteBindingStore, SqliteDedupStore,
    engine_mode, run_startup_migration,
)



def _legacy_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS chat_agent_session (
            id INTEGER PRIMARY KEY, user_id INTEGER, repo_key TEXT,
            im_app_id TEXT, im_app_secret TEXT, im_provider TEXT
        );
        CREATE TABLE IF NOT EXISTS devops_agent_session (
            id INTEGER PRIMARY KEY, repo_key TEXT, agent_type TEXT,
            im_app_id TEXT, im_app_secret TEXT, im_provider TEXT
        );
        CREATE TABLE IF NOT EXISTS unified_user_mapping (
            user_id INTEGER, gitcode_user TEXT, feishu_open_id TEXT,
            feishu_name TEXT, gitcode_nickname TEXT, app_id TEXT
        );
        """
    )
    conn.commit()


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "engine.db")
    conn = sqlite3.connect(path)
    _legacy_tables(conn)
    conn.execute(
        "INSERT INTO chat_agent_session (user_id, repo_key, im_app_id, im_app_secret) "
        "VALUES (101, '', 'app_chat_1', 'sec1')")
    conn.commit()
    _backfill(conn)
    conn.close()
    return path


def _backfill(conn) -> None:
    _mig = os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts",
                        "migrations", "001_channel_tables.py")
    spec = importlib.util.spec_from_file_location("migrations_001_wiring", _mig)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ensure_channel_tables(conn)
    module.backfill_installations(conn)


class FakeApi:
    def __init__(self):
        self.reactions = []
        self.cards = []
        self.replies = []

    async def add_reaction(self, ctx, message_id, emoji="OK"):
        self.reactions.append((ctx.app_id, message_id, emoji))
        return True

    async def send_card_to_chat(self, ctx, chat_id, text, **kwargs):
        self.cards.append((chat_id, text))
        return "om_card"

    async def reply_text(self, ctx, message_id, text):
        self.replies.append((message_id, text))
        return "om_reply"


class FakeChannel:

    def __init__(self, cfg, sender):
        self.cfg = cfg
        self.sender = sender
        self.disconnected = False

    async def connect(self, ctx):
        await asyncio.sleep(3600)

    async def disconnect(self):
        self.disconnected = True


def _fake_ctx(inst):
    scope = inst.get("scope", "user")
    return SimpleNamespace(
        app_id=inst["config"]["app_id"],
        app_secret=inst["config"].get("app_secret", ""),
        bot_type="vod_bot" if scope == "repo" else "chat_bot",
        name="fake",
    )


def _msg(mid, text="hello", sender="ou_9", chat_type=ChatType.P2P):
    return InboundMessage(
        event_id=f"evt-{mid}", message_id=mid,
        source=Source(channel_type=Type.FEISHU, chat_id="oc-1", chat_type=chat_type,
                      sender_id=sender),
        type=MsgType.TEXT, text=text, command_text=text,
    )


class Recorder:
    def __init__(self):
        self.calls = []


def _seed_channel_mapping(user_id, feishu_open_id="", dingtalk_user_id=""):
    from src.kernel import session_manager as SM
    with SM.db_lock:
        SM.db.execute(
            "CREATE TABLE IF NOT EXISTS unified_user_mapping "
            "(user_id INTEGER PRIMARY KEY, feishu_open_id TEXT DEFAULT '', "
            "dingtalk_user_id TEXT DEFAULT '')")
        cur = SM.db.execute(
            "UPDATE unified_user_mapping SET feishu_open_id=?, dingtalk_user_id=? "
            "WHERE user_id=?", (feishu_open_id, dingtalk_user_id, user_id))
        if not cur.rowcount:
            SM.db.execute(
                "INSERT INTO unified_user_mapping (user_id, feishu_open_id, dingtalk_user_id) "
                "VALUES (?,?,?)", (user_id, feishu_open_id, dingtalk_user_id))
        SM.db.commit()


def _seed_sender_identity(installation_id, platform_user_id, user_id):
    from src.kernel import session_manager as SM
    with SM.db_lock:
        SM.db.execute(
            "CREATE TABLE IF NOT EXISTS grape_t_channel_sender_identity "
            "(installation_id TEXT, platform_user_id TEXT, "
            "platform_stable_user_id TEXT, user_id TEXT)")
        SM.db.execute(
            "DELETE FROM grape_t_channel_sender_identity "
            "WHERE installation_id=? AND platform_user_id=?",
            (installation_id, platform_user_id))
        SM.db.execute(
            "INSERT INTO grape_t_channel_sender_identity "
            "(installation_id, platform_user_id, platform_stable_user_id, user_id) "
            "VALUES (?,?,?,?)", (installation_id, platform_user_id, "", str(user_id)))
        SM.db.commit()


class NoopLease:

    def try_acquire(self, key, steal_after=60, instance_timeout=45.0):
        return f"tok-{key}"

    def renew(self, key, token):
        return True

    def release(self, key, token):
        pass

    def batch_renew(self, held):
        return []

    def list_expired_or_unheld(self, cursor="", limit=100):
        return []


def _build_engine(db_path, api, rec):
    return ImEngine(
        db_path,
        registry=ChannelRegistry(),
        lease_store=NoopLease(),
        api_factory=lambda: api,
        ctx_factory=_fake_ctx,
        process_chat=lambda ctx, api_, parsed: rec.calls.append(("chat", ctx.bot_type, parsed["text"])) or asyncio.sleep(0),
        process_vod=lambda ctx, api_, parsed: rec.calls.append(("vod", ctx.bot_type, parsed["text"])) or asyncio.sleep(0),
        process_command=_fake_process_command(rec),
        handle_selection=lambda ctx, api_, chat_id, msg_id, num, pending: rec.calls.append(("selection", num)) or asyncio.sleep(0),
        get_pending_selection=lambda chat_id: rec.pending.get(chat_id) if hasattr(rec, "pending") else None,
        channel_builder=FakeChannel,
        scan_interval=3600,
    )


def _fake_process_command(rec):
    async def _cmd(ctx, api_, text, chat_id, sender_id, db, account="",
                   msg_id="", sender_open_id="", card_value=None, action_token="",
                   channel_type=""):
        rec.calls.append(("command", text, str(channel_type)))
        return "cmd-ok"
    return _cmd


async def _drive(db_path, rec, api=None, msg=None):
    api = api or FakeApi()
    engine = _build_engine(db_path, api, rec)
    await engine.start()
    await asyncio.sleep(0.1)
    try:
        channels = engine.supervisor._channels
        assert channels, "supervisor should build channel for backfilled installation"
        ch = next(iter(channels.values()))[0]
        handler = ch.cfg.inbound_handler
        exc = await handler(CancelContext(), msg or _msg("om_1"))
        assert exc is None
        return engine, api
    except Exception:
        await engine.stop()
        raise



def test_engine_mode_default_on(monkeypatch):
    monkeypatch.delenv("GRAPE_IM_ENGINE", raising=False)
    monkeypatch.setenv("GRAPE_IM_ENGINE_MODE_FILE", "/nonexistent/im_engine_mode")
    assert engine_mode() == "on"


def test_engine_mode_env_off(monkeypatch):
    monkeypatch.setenv("GRAPE_IM_ENGINE", "off")
    monkeypatch.setenv("GRAPE_IM_ENGINE_MODE_FILE", "/nonexistent/im_engine_mode")
    assert engine_mode() == "off"


def test_engine_mode_file_overrides_env(monkeypatch, tmp_path):
    mode_file = tmp_path / "im_engine_mode"
    monkeypatch.setenv("GRAPE_IM_ENGINE", "on")
    monkeypatch.setenv("GRAPE_IM_ENGINE_MODE_FILE", str(mode_file))
    mode_file.write_text("off")
    assert engine_mode() == "off"
    mode_file.write_text("on")
    assert engine_mode() == "on"
    mode_file.write_text("garbage")
    assert engine_mode() == "on"



def test_startup_migration_idempotent(db_path):
    stats1 = run_startup_migration(db_path)
    assert stats1["backfill"] == "moved-to-002_drop_legacy_im"
    stats2 = run_startup_migration(db_path)
    assert stats2["backfill"] == "moved-to-002_drop_legacy_im"
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT COUNT(*) FROM grape_t_channel_installation WHERE legacy_app_id='app_chat_1'"
    ).fetchone()
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    conn.close()
    assert rows[0] == 1
    for t in ("grape_t_channel_installation", "grape_t_channel_chat_session_binding",
              "grape_t_channel_inbound_dedup", "grape_t_channel_sender_identity",
              "grape_t_channel_inbound_message"):
        assert t in tables



async def test_router_injection_points_bound_chat_media(db_path):
    _seed_channel_mapping(101, feishu_open_id="ou_9")

    rec = Recorder()
    engine, api = await _drive(db_path, rec, msg=_msg("om_1", "hello"))
    try:
        await asyncio.sleep(0.7)
        assert any(c[0] == "chat" and c[2] == "hello" for c in rec.calls)
        assert api.reactions and api.reactions[0][2] == "OK"
        store = SqliteBindingStore(db_path)
        inst = engine_wiring._lookup_installation_by_app_sync(db_path, "app_chat_1") or {}
        binding = store.get(str(inst.get("installation_id") or "app_chat_1"), "oc-1")
        assert binding is not None and binding.agent_type in ("chat", "vod")
        from src.kernel import session_manager as SM
        with SM.db_lock:
            msg_row = SM.db.execute(
                "SELECT text FROM grape_t_channel_inbound_message "
                "WHERE message_id='om_1'").fetchone()
            dedup_row = SM.db.execute(
                "SELECT state FROM grape_t_channel_inbound_dedup "
                "WHERE message_id='om_1'").fetchone()
        assert msg_row and msg_row[0] == "hello"
        assert dedup_row and dedup_row[0] == "marked"
    finally:
        await engine.stop()


async def test_router_unbound_sender_gets_binding_card(db_path):
    rec = Recorder()
    engine, api = await _drive(db_path, rec, msg=_msg("om_2", "hi", sender="ou_unknown"))
    try:
        await asyncio.sleep(0.7)
        assert not any(c[0] in ("chat", "vod") for c in rec.calls)
        assert api.cards and "绑定" in api.cards[0][1]
    finally:
        await engine.stop()


async def test_router_command_and_dedup(db_path):
    _seed_channel_mapping(101, feishu_open_id="ou_9")

    rec = Recorder()
    api = FakeApi()
    engine = _build_engine(db_path, api, rec)
    await engine.start()
    await asyncio.sleep(0.1)
    try:
        handler = next(iter(engine.supervisor._channels.values()))[0].cfg.inbound_handler
        assert await handler(CancelContext(), _msg("om_3", "/repo")) is None
        assert any(c[0] == "command" and c[1] == "/repo" for c in rec.calls)
        assert api.replies and api.replies[0][1] == "cmd-ok"
        rec.calls.clear()
        assert await handler(CancelContext(), _msg("om_3", "/repo")) is None
        assert not rec.calls
    finally:
        await engine.stop()


async def test_router_pending_selection(db_path):
    _seed_channel_mapping(101, feishu_open_id="ou_9")

    rec = Recorder()
    rec.pending = {"oc-1": {"action": "repo", "items": []}}
    engine, api = await _drive(db_path, rec, msg=_msg("om_4", "2"))
    try:
        await asyncio.sleep(0.7)
        assert any(c[0] == "selection" and c[1] == "2" for c in rec.calls)
    finally:
        await engine.stop()


async def test_router_agent_vod_track(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO devops_agent_session (repo_key, agent_type, im_app_id, im_app_secret) "
        "VALUES ('gitcode:acme/web', 'vod', 'app_vod_1', 'secv')")
    _backfill(conn)
    conn.commit()
    conn.close()

    rec = Recorder()
    api = FakeApi()
    engine = ImEngine(
        db_path, registry=ChannelRegistry(), lease_store=NoopLease(),
        api_factory=lambda: api, ctx_factory=_fake_ctx,
        process_chat=lambda ctx, api_, parsed: rec.calls.append(("chat", ctx.bot_type)) or asyncio.sleep(0),
        process_vod=lambda ctx, api_, parsed: rec.calls.append(("vod", ctx.bot_type)) or asyncio.sleep(0),
        channel_builder=FakeChannel, scan_interval=3600,
    )
    await engine.start()
    await asyncio.sleep(0.1)
    try:
        assert engine.supervisor._channels
        ch = next(c for c, _ in engine.supervisor._channels.values()
                  if c.cfg.raw.get("app_id") == "app_vod_1")
        handler = ch.cfg.inbound_handler
        c = sqlite3.connect(db_path)
        app_cfg = c.execute(
            "SELECT id FROM grape_t_channel_installation WHERE legacy_app_id='app_vod_1'").fetchone()
        c.close()
        _seed_sender_identity(str(app_cfg[0]), "ou_9", 7)
        assert await handler(CancelContext(), _msg("om_5", "check ci")) is None
        await asyncio.sleep(0.7)
        assert any(c[0] == "vod" and c[1] == "vod_bot" for c in rec.calls)
    finally:
        await engine.stop()



async def test_engine_stop_health_and_rollback(db_path):
    rec = Recorder()
    engine = _build_engine(db_path, FakeApi(), rec)
    await engine.start()
    await asyncio.sleep(0.1)
    assert engine.health()["engine"] == "on" and engine.health()["running"] is True
    ch = next(iter(engine.supervisor._channels.values()))[0]
    await engine.stop()
    assert engine.health()["running"] is False
    assert ch.disconnected is True
    await engine.stop()



def test_dedup_store_two_phase(db_path):
    run_startup_migration(db_path)
    store = SqliteDedupStore()
    assert store.try_claim("inst-1", "m-1", "tok") is True
    assert store.seen("inst-1", "m-1") is True
    assert store.try_claim("inst-1", "m-1", "tok2") is False
    assert store.mark("inst-1", "m-1") is True
    store.release("inst-1", "m-1")
    assert store.seen("inst-1", "m-1") is False


def test_binding_store_upsert_roundtrip(db_path):
    from src.domains.runtime.im.engine.session import SessionBinding
    run_startup_migration(db_path)
    store = SqliteBindingStore(db_path)
    assert store.get("inst-1", "oc-1") is None
    b = SessionBinding(installation_id="inst-1", binding_key="oc-1",
                       chat_type="group", scope=Scope.REPO,
                       repo_key="gitcode:acme/web", agent_type="vod")
    store.upsert(b)
    got = store.get("inst-1", "oc-1")
    assert got is not None
    assert got.repo_key == "gitcode:acme/web" and got.agent_type == "vod"
    b2 = SessionBinding(installation_id="inst-1", binding_key="oc-1",
                        chat_type="group", scope=Scope.REPO,
                        repo_key="gitcode:acme/api", agent_type="vod")
    store.upsert(b2)
    assert store.get("inst-1", "oc-1").repo_key == "gitcode:acme/api"


def test_start_im_engine_supports_mysql_backend(monkeypatch, db_path):
    class _FakeEngine:
        async def start(self):
            self.started = True

    monkeypatch.setenv("DEVOPS_DB_BACKEND", "mysql")
    engine_wiring._reset_backend_cache()
    monkeypatch.setattr(engine_wiring, "ImEngine", lambda path: _FakeEngine())
    try:
        engine = asyncio.run(engine_wiring.start_im_engine(db_path))
        assert engine is not None
        assert engine.started is True
        assert engine_wiring._is_mysql_backend() is True
    finally:
        engine_wiring._reset_backend_cache()


def test_inbound_to_parsed_contract():
    from src.domains.runtime.im.engine_wiring import _inbound_to_parsed
    msg = InboundMessage(
        event_id="e1", message_id="om_9",
        source=Source(channel_type=Type.FEISHU, chat_id="oc-2",
                      chat_type=ChatType.GROUP, sender_id="ou_1"),
        type=MsgType.TEXT, text="/repo", command_text="/repo",
        media_refs=[],
    )
    parsed = _inbound_to_parsed(msg)
    assert parsed["chat_id"] == "oc-2" and parsed["chat_type"] == "group"
    assert parsed["sender_open_id"] == "ou_1" and parsed["message_id"] == "om_9"
    assert parsed["type"] == "message" and parsed["text"] == "/repo"


def test_app_dedup_releases_when_channel_is_gone(db_path):
    class _Sup:
        def __init__(self):
            self._channels = {}

    engine = ImEngine(db_path, registry=ChannelRegistry(), lease_store=NoopLease(),
                      scan_interval=3600)
    engine.supervisor = _Sup()
    cfg = ChannelConfig(type=Type.FEISHU, raw={"app_id": "cli_dedup", "app_secret": "s"},
                        installation_id="inst-a", scope=Scope.USER)

    assert engine._feishu_factory(cfg) is not None
    assert engine._feishu_factory(cfg) is not None

    live = engine._feishu_factory(cfg)
    engine.supervisor._channels["inst-a"] = (live, CancelContext())
    assert engine._feishu_factory(cfg) is None

    engine.supervisor._channels.pop("inst-a")
    assert engine._feishu_factory(cfg) is not None


def test_ui_write_through_sync_and_revoke(db_path, monkeypatch):
    monkeypatch.setenv("DEVOPS_DB_PATH", db_path)
    run_startup_migration(db_path)
    from src.kernel import session_manager as SM

    def _ui_rows():
        with SM.db_lock:
            return SM.db.execute(
                "SELECT status, config FROM grape_t_channel_installation "
                "WHERE legacy_app_id='cli_ui_1' AND scope='repo'").fetchall()

    assert engine_wiring.sync_installation(
        "repo", repo_key="gitcode:acme/api", app_id="cli_ui_1", app_secret="sec1") is True

    rows = _ui_rows()
    assert len(rows) == 1 and rows[0][0] == "active"
    assert json.loads(rows[0][1])["app_secret"] == "sec1"

    assert engine_wiring.sync_installation(
        "repo", repo_key="gitcode:acme/api", app_id="cli_ui_1") is True
    rows = _ui_rows()
    assert len(rows) == 1 and json.loads(rows[0][1])["app_secret"] == "sec1"

    assert engine_wiring.revoke_installation(
        "repo", repo_key="gitcode:acme/api", app_id="cli_ui_1") is True
    assert _ui_rows()[0][0] == "revoked"

    assert engine_wiring.sync_installation(
        "repo", repo_key="gitcode:acme/api", app_id="cli_ui_1", app_secret="sec1") is True
    assert _ui_rows()[0][0] == "active"

def test_card_action_translation_keeps_open_message_id_and_context():
    from src.domains.runtime.im.adapters.feishu.inbound import parse_card_action, parsed_to_inbound

    raw = {
        "header": {"event_id": "evt_hash_32"},
        "event": {
            "operator": {"open_id": "ou_1"},
            "context": {"open_chat_id": "oc_1", "open_message_id": "om_card_1"},
            "action": {"value": {"cmd": "/bind 1", "scene": "s1"}},
            "token": "tok_abc",
        },
    }
    parsed = parse_card_action(raw)
    assert parsed["_reply_id"] == "om_card_1" and parsed["message_id"] == "evt_hash_32"

    msg = parsed_to_inbound(parsed, raw)
    assert msg.reply_to is not None and msg.reply_to.message_id == "om_card_1"

    back = engine_wiring._inbound_to_parsed(msg)
    assert back["_reply_id"] == "om_card_1"
    assert back["message_id"] == "evt_hash_32"
    assert back["_card_value"] == {"cmd": "/bind 1", "scene": "s1"}
    assert back["_action_token"] == "tok_abc"
    assert engine_wiring._reply_msg_id(msg) == "om_card_1"


def test_plain_message_reply_id_is_message_id():
    from src.domains.runtime.im.adapters.feishu.inbound import parsed_to_inbound
    parsed = {"type": "message", "text": "hi", "chat_id": "oc_1", "chat_type": "p2p",
              "sender_open_id": "ou_1", "message_id": "om_normal_1", "msg_type": "text"}
    msg = parsed_to_inbound(parsed, {})
    assert engine_wiring._reply_msg_id(msg) == "om_normal_1"
    assert engine_wiring._inbound_to_parsed(msg).get("_reply_id") in (None, "om_normal_1")



def test_lookup_user_sync_dingtalk_column(tmp_path):
    _seed_channel_mapping(101, feishu_open_id="ou_x", dingtalk_user_id="staff-1")
    path = str(tmp_path / "identity.db")

    assert engine_wiring._lookup_user_sync(path, "inst-1", "staff-1", "dingtalk") == "101"
    assert engine_wiring._lookup_user_sync(path, "inst-1", "ou_x", "dingtalk") == ""
    assert engine_wiring._lookup_user_sync(path, "inst-1", "ou_x") == "101"


async def test_router_unbound_bind_command_writes_identity(db_path, monkeypatch):
    inst_id = sqlite3.connect(db_path).execute(
        "SELECT id FROM grape_t_channel_installation LIMIT 1").fetchone()[0]
    monkeypatch.setattr(engine_wiring, "_lookup_installation_by_app_sync",
                        lambda db, app: {"installation_id": inst_id, "scope": "user",
                                         "owner_user_id": "101", "repo_key": "",
                                         "config": {"app_id": app}, "status": "active"})
    bound: list = []

    def _lookup_user(db, inst, open_id, channel_type="feishu"):
        return "101" if open_id == "staff-1" and "staff-1" in bound else ""

    def _bind(db, inst, scope, owner, open_id, stable_id=""):
        bound.append(open_id)
        return str(owner)

    monkeypatch.setattr(engine_wiring, "_lookup_user_sync", _lookup_user)
    monkeypatch.setattr(engine_wiring, "_bind_identity_sync", _bind)

    rec = Recorder()
    api = FakeApi()
    engine, api = await _drive(db_path, rec, api,
                              msg=_msg("om_b1", "/绑定", sender="staff-1"))
    try:
        await asyncio.sleep(0.3)
        assert bound == [], "/绑定 第一步不得落库"
        assert api.cards and "确认绑定" in api.cards[-1][1]

        handler = next(iter(engine.supervisor._channels.values()))[0].cfg.inbound_handler
        await handler(CancelContext(), _msg("om_b2", "/确认绑定", sender="staff-1"))
        await asyncio.sleep(0.3)
        assert bound == ["staff-1"]
        assert any("已绑定" in text for _, text in api.cards)

        await handler(CancelContext(), _msg("om_b3", "你好", sender="staff-1"))
        await asyncio.sleep(0.8)
        assert any(c[0] == "chat" for c in rec.calls)
    finally:
        await engine.stop()


def test_bind_identity_rejected_for_repo_scope(db_path):
    run_startup_migration(db_path)
    assert engine_wiring._bind_identity_sync(db_path, "inst-repo", "repo", "101",
                                             "staff-9") == ""
    conn = sqlite3.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM grape_t_channel_sender_identity").fetchone()[0]
    conn.close()
    assert n == 0


def test_channel_health_tracker_wires_alert_sink(db_path):
    from src.domains.runtime.im.channel_health import ChannelHealthTracker

    engine = _build_engine(db_path, FakeApi(), Recorder())
    assert isinstance(engine.health_tracker, ChannelHealthTracker)
    assert engine.health_tracker._alert_sink is not None, "引擎未注入 alert_sink"
