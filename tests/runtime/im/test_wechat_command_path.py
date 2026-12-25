import asyncio
import os

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "..")
os.environ["DEVOPS_DB_PATH"] = os.path.join(SRC_DIR, "data", "test_sessions.db")

from src.domains.runtime.im.channel.channel import CancelContext, ChannelConfig
from src.domains.runtime.im.channel.message import InboundMessage, Source
from src.domains.runtime.im.channel.types import ChatType, MsgType, Scope, Type
from src.domains.runtime.im.engine_wiring import ImEngine, sync_installation


_APP_ID = "cli_wxcmd1"
_OWNER_UID = "71410"
_SENDER = "wx_sender_cmdpath"


def _clean_rows():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_channel_sender_identity WHERE platform_user_id=?",
                  (_SENDER,))
        c.execute("DELETE FROM grape_t_channel_installation WHERE legacy_app_id=?",
                  (_APP_ID,))
        db.commit()


def test_wechat_apply_command_passes_channel_type():
    _clean_rows()
    try:
        assert sync_installation(
            "user", owner_user_id=_OWNER_UID, app_id=_APP_ID, app_secret="sec",
            channel_type="wechat") is True
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            row = c.execute("SELECT id FROM grape_t_channel_installation "
                            "WHERE legacy_app_id=? AND status='active'",
                            (_APP_ID,)).fetchone()
            inst_id = row[0]
            c.execute("INSERT OR REPLACE INTO grape_t_channel_sender_identity "
                      "(installation_id, platform_user_id, "
                      " platform_stable_user_id, user_id) VALUES (?,?,?,?)",
                      (inst_id, _SENDER, "", _OWNER_UID))
            db.commit()

        recorded = {}

        async def fake_process_command(ctx, egress, text, chat_id, sender_id, db_,
                                       account="", msg_id="", sender_open_id="",
                                       card_value=None, action_token="",
                                       channel_type=""):
            recorded["text"] = text
            recorded["channel_type"] = str(channel_type)
            return ""

        db_path = os.environ["DEVOPS_DB_PATH"]
        engine = ImEngine(db_path, process_command=fake_process_command)
        cfg = ChannelConfig(
            type=Type.WECHAT,
            raw={"app_id": _APP_ID, "app_secret": "sec", "bot_token": "tok"},
            installation_id=inst_id, scope=Scope.USER)
        try:
            assert engine._wechat_factory(cfg) is not None, "微信工厂应成功装配 Router"
            handler = cfg.inbound_handler
            assert handler is not None
            msg = InboundMessage(
                event_id="e_wx_cmd_1", message_id="om_wx_cmd_1",
                source=Source(channel_type=Type.WECHAT, chat_id="wx_chat_cmdpath",
                              chat_type=ChatType.P2P, sender_id=_SENDER),
                type=MsgType.TEXT, text="/repo", command_text="/repo", media_refs=[])
            exc = asyncio.run(handler(CancelContext(), msg))
            assert exc is None, f"router handle failed: {exc!r}"
            assert recorded.get("text") == "/repo"
            assert recorded.get("channel_type") == "wechat", \
                "apply_command 必须透传微信 channel_type，否则命令提示退回飞书文案"
        finally:
            engine._built_apps.clear()
    finally:
        _clean_rows()
