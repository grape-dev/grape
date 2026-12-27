
import sys
import threading
from unittest.mock import patch

import pytest



class _DbProxy:
    def __getattr__(self, attr):
        import src.kernel.session_manager as _sm
        return getattr(_sm.db, attr)


class _DbLockProxy:
    def __enter__(self):
        import src.kernel.session_manager as _sm
        self._real = _sm.db_lock
        return self._real.__enter__()

    def __exit__(self, *args):
        return self._real.__exit__(*args)


db = _DbProxy()
db_lock = _DbLockProxy()

_PATCH_DB_MODULES = (
    "src.kernel.session_manager", "src.domains.runtime.event_store", "src.domains.runtime.pipeline.event_pipeline",
    "src.domains.mgmt.user.db", "src.api.session_store", "src.domains.runtime.issues_center",
    "src.api.db_setup", "src.domains.runtime.routes.events", "src.api.token_resolver",
)


@pytest.fixture(autouse=True)
def _mock_db(monkeypatch):
    import sqlite3
    import src.kernel.session_manager as _sm
    import src.api.db_setup as _dbs
    _conn = sqlite3.connect(":memory:", check_same_thread=False)
    _lock = threading.RLock()
    _real_db, _real_lock = _sm.db, _sm.db_lock
    for _name in _PATCH_DB_MODULES:
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        monkeypatch.setattr(_mod, "db", _conn, raising=False)
        monkeypatch.setattr(_mod, "db_lock", _lock, raising=False)
    _dbs.init_database()
    yield
    for _m in list(sys.modules.values()):
        try:
            if getattr(_m, "db", None) is _conn:
                _m.db = _real_db
            if getattr(_m, "db_lock", None) is _lock:
                _m.db_lock = _real_lock
        except Exception:
            pass
    try:
        from src.domains.runtime.pipeline.event_pipeline import wait_pi_refresh_drain
        if not wait_pi_refresh_drain(timeout=35.0):
            import logging
            logging.getLogger("devops-bot").warning(
                "test teardown: pi-refresh threads still in flight at close")
    except Exception:
        pass
    _conn.close()


from src.api import git_repo_api as gra
from src.kernel import outbound_ledger as ol

RK = "gitcode:test/i4439pf"

_CLEAN_SQL = [
    f"DELETE FROM events WHERE repo_key LIKE 'gitcode:test/i4439pf%'",
    f"DELETE FROM event_skipped WHERE repo_key LIKE 'gitcode:test/i4439pf%'",
    f"DELETE FROM event_active_guard WHERE repo_key LIKE 'gitcode:test/i4439pf%'",
    f"DELETE FROM issue_state WHERE repo_key LIKE 'gitcode:test/i4439pf%'",
    f"DELETE FROM issue WHERE repo_key LIKE 'gitcode:test/i4439pf%'",
    f"DELETE FROM agent_tasks WHERE repo_key LIKE 'gitcode:test/i4439pf%'",
    f"DELETE FROM outbound_content_ledger WHERE repo_key LIKE 'gitcode:test/i4439pf%'",
]

_MARKER = "<!-- grape-auto-comment -->"


def _clean():
    ol._ensure_table()
    with ol._TTL_LOCK:
        ol._TTL_SET.clear()
    with db_lock:
        c = db.cursor()
        for sql in _CLEAN_SQL:
            try:
                c.execute(sql)
            except Exception:
                pass
        db.commit()


def _passthrough_translate(provider, resource, op, neutral, ctx=None):
    return {k: v for k, v in (neutral or {}).items() if v != ""}


class _VcsRecorder:

    def __init__(self, resp=None):
        self.calls = []
        self._resp = resp or {"number": 5, "title": "t"}

    def __call__(self, p, method, url, token, payload=None):
        self.calls.append({"method": method, "url": url, "token": token, "body": payload})
        return self._resp


def _create_pull_with_body(body_text, number=40):
    _pb = gra.PRCreateBody()
    _pb.title = "feat: #4439"
    _pb.head = "feat/issue-4439"
    _pb.base = "main"
    _pb.body = body_text
    rec = _VcsRecorder(resp={"number": number, "title": "t"})
    with patch.object(gra, "_vcs_req", side_effect=rec), \
         patch.object(gra, "_repo_token", return_value="t"), \
         patch.object(gra, "translate_inbound", side_effect=_passthrough_translate):
        gra.create_pull("test", "i4439pf", _pb, user={"username": "u"}, p="gitcode")
    return rec


def _update_pull_with_body(body_text, number=21):
    _pu = gra.PRUpdateBody(body=body_text)
    rec = _VcsRecorder(resp={"number": number, "title": "t"})
    with patch.object(gra, "_vcs_req", side_effect=rec), \
         patch.object(gra, "_repo_token", return_value="t"):
        gra.update_pull("test", "i4439pf", number, _pu,
                        user={"username": "u"}, p="gitcode")
    return rec



def test_create_pull_body_verbatim_no_marker():
    _clean()
    orig = "## Summary\n\n修复 PR body 漂移。\n\n## Evidence\n- Before: 带标记\n- After: 一致"
    rec = _create_pull_with_body(orig)
    posts = [c for c in rec.calls if c["method"] == "POST"]
    assert posts, "必须发出 POST"
    assert posts[-1]["body"]["body"] == orig, \
        f"转发上游的 body 必须与入参逐字节一致，实际：{posts[-1]['body']['body']!r}"
    assert _MARKER not in posts[-1]["body"]["body"]


def test_create_pull_body_with_marker_literal_passthrough():
    _clean()
    orig = f"正文开头\n{_MARKER}\n正文结尾"
    rec = _create_pull_with_body(orig, number=41)
    sent = [c for c in rec.calls if c["method"] == "POST"][-1]["body"]["body"]
    assert sent == orig, "含标记字面量的 body 必须原样透传（不追加、不剥离、不改写）"
    assert sent.count(_MARKER) == 1, "不得追加第二个标记"



def test_update_pull_body_verbatim_no_marker():
    _clean()
    orig = "PR 原始描述\n\nMerge Danger: low"
    rec = _update_pull_with_body(orig)
    patches = [c for c in rec.calls if c["method"] == "PATCH"]
    assert patches, "必须发出 PATCH"
    assert patches[-1]["body"]["body"] == orig, \
        f"转发上游的 body 必须与入参逐字节一致，实际：{patches[-1]['body']['body']!r}"
    assert _MARKER not in patches[-1]["body"]["body"]


def test_update_pull_repeated_backfill_no_accumulation():
    _clean()
    orig = "PR 原始描述"
    rec1 = _update_pull_with_body(orig)
    sent1 = [c for c in rec1.calls if c["method"] == "PATCH"][-1]["body"]["body"]
    readback = sent1
    rec2 = _update_pull_with_body(readback)
    sent2 = [c for c in rec2.calls if c["method"] == "PATCH"][-1]["body"]["body"]
    rec3 = _update_pull_with_body(sent2)
    sent3 = [c for c in rec3.calls if c["method"] == "PATCH"][-1]["body"]["body"]
    assert sent1 == sent2 == sent3 == orig, "多轮回填不得产生累积追加"
    assert len(sent3) == len(orig), "多轮回填不得变长（28 字符标记逐轮累积即回归）"



@pytest.fixture
def cli_client(monkeypatch):
    from fastapi.testclient import TestClient
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key

    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 98701, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": "gitcode:test/i4439pf"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token",
                        lambda *a, **k: "bot_tok")
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_cli_create_pull_body_verbatim(cli_client, monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "body": body})
        return {"ok": True, "number": 9, "title": "t"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    orig = "CLI 建 PR 正文"
    r = cli_client.post("/api/git-repo/test/i4439pf/pulls", json={
        "title": "feat: #4439", "head": "feat/x", "base": "main", "body": orig,
    })
    assert r.status_code == 200, r.text
    sent = recorded[-1]["body"]
    assert sent["body"] == orig, f"CLI 路径 body 必须逐字节一致，实际：{sent['body']!r}"
    assert _MARKER not in sent["body"]


def test_cli_update_pull_body_verbatim(cli_client, monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "body": body})
        return {"ok": True, "number": 9, "title": "t"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    orig = "CLI 更新 PR 正文"
    base = "/api/git-repo/test/i4439pf/pulls/9"
    for i in range(3):
        r = cli_client.patch(base, json={"body": orig})
        assert r.status_code == 200, r.text
        sent = recorded[-1]["body"]["body"]
        assert sent == orig, f"第 {i + 1} 轮回填后 body 漂移：{sent!r}"



def test_outbound_ledger_strip_marker_keeps_legacy_reconciliation():
    plain = "存量 PR 正文"
    legacy = f"存量 PR 正文\n{_MARKER}"
    assert ol.strip_marker(legacy) == plain, "strip_marker 须剥离标记与残留换行"
    assert ol.content_hash_md5(legacy) == ol.content_hash_md5(plain), \
        "存量带标记正文与新写入纯原文必须算出同一指纹（对账两侧同构）"
    assert ol.strip_marker(plain) == plain
    assert ol.content_hash_md5(plain) == ol.content_hash_md5(plain)



def test_issues_write_points_keep_current_contract():
    import inspect
    for fn_name, fn in [("create_issue", gra.create_issue),
                        ("update_issue", gra.update_issue)]:
        src = inspect.getsource(fn)
        assert _MARKER in src, (
            f"{fn_name} 不在 #4439 范围（issues 写面由 #4331/#3598 跟踪），"
            f"不得顺手移除其标记行为"
        )
    assert _MARKER in inspect.getsource(gra.create_pull_comment), (
        "create_pull_comment 评论写点不在 #4439 范围（#4289/#4060 跟踪），不得顺手移除"
    )
