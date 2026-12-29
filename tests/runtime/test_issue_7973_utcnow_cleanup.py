"""Issue #7973: no datetime.utcnow() left in src and linked UTC writers keep naive UTC format."""
import ast
import asyncio
import datetime as _dt_module
import os
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))


@contextmanager
def _error_on_deprecation():
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        yield


def _assert_naive_utc_iso(value):
    assert isinstance(value, str)
    dt = datetime.fromisoformat(value)
    assert dt.tzinfo is None
    delta = abs(datetime.now(timezone.utc).replace(tzinfo=None) - dt)
    assert delta < timedelta(minutes=2)


def test_src_has_no_datetime_utcnow():
    offenders = []
    for path in Path(ROOT, "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "utcnow":
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []


def test_devstage_signature_date_uses_utc():
    from src.domains.runtime.im.devstage_client import _build_auth_header
    with _error_on_deprecation():
        _, sdk_date, _ = _build_auth_header(
            "GET", "https://devstation.myhuaweicloud.com/v1/items", None, "ak", "sk")
    parsed = datetime.strptime(sdk_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    assert abs(parsed - datetime.now(timezone.utc)) < timedelta(minutes=2)


def test_inject_bot_agent_env_logs_naive_utc_iso(monkeypatch):
    import src.domains.runtime.pipeline.event_pipeline as ep
    monkeypatch.setattr(ep, "_resolve_bot_username_info", lambda _rk: ("", "none"))
    logs = []
    with _error_on_deprecation():
        ep._inject_bot_agent_env({}, "gitcode:octo/issue7973", "coding", agent_logs=logs)
    assert logs
    for entry in logs:
        _assert_naive_utc_iso(entry["time"])


def test_chat_handler_record_time_is_naive_utc_iso(monkeypatch):
    monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")

    async def _fake_consume(*a, **k):
        yield ("done", {"exit_code": 0, "text": "LOCAL_OK", "oc_session_id": "ses_7973"})

    from src.domains.runtime.im.feishu_async import BotContext
    from src.domains.runtime.im.handler_async import _process_chat_inner_async
    history = []
    ctx = BotContext(app_id="cli_chat", app_secret="s", bot_type="chat_bot", name="chat-test")
    parsed = {
        "type": "message", "text": "check", "chat_id": "chat_7973",
        "message_id": "msg_7973", "sender_id": "user_1", "sender_open_id": "ou_1",
    }
    with patch("src.domains.runtime.engine.service.enqueue_task") as m_enq, \
         patch("src.domains.runtime.engine.engine_select.resolve_local_engine", return_value=1), \
         patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
         patch("src.domains.runtime.im.handler_async.consume_stream_async", side_effect=_fake_consume):
        with _error_on_deprecation():
            asyncio.run(_process_chat_inner_async(
                ctx, AsyncMock(), parsed, "check",
                repo_key="gitcode:octo/issue7973", repository="octo/issue7973",
                msg_id="msg_7973", chat_id="chat_7973", sess="sess_7973",
                history=history, oc_sid="", cc_sid="", is_new=False,
                bind_account="", exec_account="gitcode:octo/issue7973",
            ))
    m_enq.assert_not_called()
    assert history
    _assert_naive_utc_iso(history[-1]["time"])


def test_vod_handler_completed_at_is_naive_utc_iso(monkeypatch):
    monkeypatch.setenv("DEVOPS_EXECUTION_MODE", "direct")

    async def _fake_consume(*a, **k):
        yield ("done", {"exit_code": 0, "text": "created https://gitcode.com/octo/repo/issues/123",
                        "oc_session_id": "ses_vod_7973"})

    captured = {}
    _tok = type("_Tok", (), {"token": "tk_fake", "level": "bot"})()
    with patch("src.kernel.token_service.resolve_repo_token", return_value=_tok), \
         patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=1), \
         patch("src.domains.runtime.engine.engine_select.engine_name", return_value="opencode"), \
         patch("src.domains.runtime.im.vod_handler_async.consume_stream_async", side_effect=_fake_consume), \
         patch("src.domains.runtime.event_store.append_event", return_value=7973), \
         patch("src.domains.runtime.event_store.update_event_complete",
               side_effect=lambda *a, **kw: captured.update(kw)):
        with _error_on_deprecation():
            asyncio.run(_execute_vod(repo_key="gitcode:octo/issue7973",
                                     agent_session={"backend": "opencode", "skill": "vod",
                                                    "skill_id": 0, "repo_gitcode_token": ""},
                                     conv={"id": 0, "runtime_session_id": ""},
                                     evt={"type": "vod_signal", "issue_id": "",
                                          "payload": {"im_chat_id": "chat_7973"}}))
    assert captured.get("completed_at")
    _assert_naive_utc_iso(captured["completed_at"])


def _execute_vod(**kwargs):
    from src.domains.runtime.im.vod_handler_async import _execute_vod_agent
    return _execute_vod_agent(**kwargs)


def test_repos_cache_freshness_handles_utc_synced_at(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.auth import grape_account_db as acct_db
    from src.domains.platform import visibility

    user = {"id": 79731, "username": "u_7973", "auth_type": "jwt", "org_id": 0}
    cached = [{"repo_key": "gitcode:me/r", "full_name": "me/r",
               "owner": "me", "name": "r", "is_admin": True}]
    synced_at = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    calls = []
    utc_now_calls = []

    class _ShiftedLocalDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return (datetime.now(timezone.utc) + timedelta(hours=8)).replace(tzinfo=None)
            utc_now_calls.append(tz)
            return datetime.now(tz)

    monkeypatch.setattr(_dt_module, "datetime", _ShiftedLocalDatetime)
    monkeypatch.setattr(repos_route, "_repo_listable_providers", lambda: {"gitcode"})
    monkeypatch.setattr(visibility, "is_platform_visible", lambda p: True)
    monkeypatch.setattr(acct_db, "list_platform_links",
                        lambda uid: [{"provider": "gitcode", "token_usable": True, "source": "pat"}])
    monkeypatch.setattr(repos_route.user_db, "get_user_repos", lambda uid: list(cached))
    monkeypatch.setattr(repos_route.user_db, "get_user_repos_synced_at", lambda uid: synced_at)
    monkeypatch.setattr(repos_route, "_filter_repos", lambda uid, repos, org_id=0, q="": list(repos))
    monkeypatch.setattr(repos_route, "_start_stale_probe_async", lambda *a, **kw: None)
    monkeypatch.setattr(repos_route, "with_oauth_token",
                        lambda user, provider, fn, *a, **kw: calls.append(provider))

    with _error_on_deprecation():
        result = repos_route.list_member_repos(user, provider="", refresh=0)
    assert result["_cached"] is True
    assert calls == []
    assert utc_now_calls == [timezone.utc]


def test_settings_reveal_window_uses_utc_string():
    from src.domains.mgmt.routes.settings import _REVEAL_WINDOW_SECONDS, _count_reveals_in_window
    from src.kernel.session_manager import db, db_lock

    uid = "user_7973_utcnow"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_credential_reveal_log WHERE user_id=?", (uid,))
        c.execute("INSERT INTO grape_t_credential_reveal_log (user_id, provider, field, ip) VALUES (?,?,?,?)",
                  (uid, "huawei_cloud", "ak", "127.0.0.1"))
        old = (datetime.now(timezone.utc).replace(tzinfo=None)
               - timedelta(seconds=_REVEAL_WINDOW_SECONDS + 60)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("INSERT INTO grape_t_credential_reveal_log (user_id, provider, field, ip, created_at) "
                  "VALUES (?,?,?,?,?)", (uid, "huawei_cloud", "sk", "127.0.0.1", old))
        db.commit()
    try:
        with _error_on_deprecation():
            assert _count_reveals_in_window(uid) == 1
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM grape_t_credential_reveal_log WHERE user_id=?", (uid,))
            db.commit()
