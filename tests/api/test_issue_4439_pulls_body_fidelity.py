"""Issue #4439：`grape git-repo pulls create/update` 的 PR body 与入参逐字节一致。

缺陷：`create_pull` / `update_pull` 对非空 body 无条件追加
`<!-- grape-auto-comment -->`（Issue #372 §30 旧行为），导致：
- 建 PR 返回的 `description` 末尾带标记，与调用方传入 body 不一致；
- `pulls update` 回写不含标记的 body 时又被补一次，多轮 update 反复补写，
  回读永远带标记、逐轮累积。

修复（与 Spec 一致）：删除 pulls create/update 两处写侧注入，令写入
body == 入参 body；保留 `src/kernel/outbound_ledger.py` 的
`strip_marker` / `content_hash_md5` 作为存量带标记正文的对账兼容。
issues 写面（create_issue/update_issue）与评论写面
（create_issue_comment/create_pull_comment）不在本 Issue 范围
（#4331/#3598、#4289/#4060 独立跟踪），行为保持不变。

Seams（公开接口，一 seam 一测试）：
- S1 create_pull（POST /pulls）：转发上游的 body 与入参逐字节一致；
  重复语义——含标记字面量的入参原样透传（不追加、不剥离、不改写）。
- S2 update_pull（PATCH /pulls/{n}）：同口径；多轮回写不累积。
- S3 CLI 路径（/api/git-repo 网关端点）：POST/PATCH body 逐字节一致
  （Agent 实际调用面）。
- S4 对账兼容：outbound_ledger 对「存量带标记正文」的指纹剥离口径不回归
  ——content_hash_md5(带标记正文) == content_hash_md5(纯原文)，
  存量 PR（含历史标记）回声判定不受本改动影响。
- S5 范围边界：issues 写面（create_issue/update_issue）仍按原口径追加标记
  （越界不动作的守护断言，防止本 PR 顺手改掉同族写点）。
"""

import sys
import threading
from unittest.mock import patch

import pytest

# 测试隔离（与 test_issue_453_outbound_ledger.py 同款 mock 方案）：每测试独立
# 内存库，防混跑时 reload(session_manager) 重绑全局 db 单例造成写读分裂。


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
    """每测试独立内存库：建表走真实 init_database（内部函数级 import 取到 mock）。"""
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
    """中性字典原样透传（空值过滤对齐网关语义），便于断言转发上游的 body 逐字一致。"""
    return {k: v for k, v in (neutral or {}).items() if v != ""}


class _VcsRecorder:
    """mock _vcs_req：记录每次调用的 (method, url, token, payload)。"""

    def __init__(self, resp=None):
        self.calls = []
        self._resp = resp or {"number": 5, "title": "t"}

    def __call__(self, p, method, url, token, payload=None):
        self.calls.append({"method": method, "url": url, "token": token, "body": payload})
        return self._resp


def _create_pull_with_body(body_text, number=40):
    """调 create_pull，返回 recorder（含全部上游调用）。"""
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
    """调 update_pull 回填 body，返回 recorder。"""
    _pu = gra.PRUpdateBody(body=body_text)
    rec = _VcsRecorder(resp={"number": number, "title": "t"})
    with patch.object(gra, "_vcs_req", side_effect=rec), \
         patch.object(gra, "_repo_token", return_value="t"):
        gra.update_pull("test", "i4439pf", number, _pu,
                        user={"username": "u"}, p="gitcode")
    return rec


# ===========================================================================
# S1: create_pull（POST /pulls）——建 PR 转发上游的 body 逐字等于入参
# ===========================================================================

def test_create_pull_body_verbatim_no_marker():
    """S1-AC1：POST 转发上游的 body 与入参逐字节一致（无标记追加）。"""
    _clean()
    orig = "## Summary\n\n修复 PR body 漂移。\n\n## Evidence\n- Before: 带标记\n- After: 一致"
    rec = _create_pull_with_body(orig)
    posts = [c for c in rec.calls if c["method"] == "POST"]
    assert posts, "必须发出 POST"
    assert posts[-1]["body"]["body"] == orig, \
        f"转发上游的 body 必须与入参逐字节一致，实际：{posts[-1]['body']['body']!r}"
    assert _MARKER not in posts[-1]["body"]["body"]


def test_create_pull_body_with_marker_literal_passthrough():
    """S1-AC2：入参 body 本身含标记字面量 → 原样透传，不追加第二个标记。

    防假通过：旧实现的 `not in _body` 守卫会让「入参已含标记」的用例静默
    通过（守卫只防重复，不防改写）——本用例钉死透传语义。
    """
    _clean()
    orig = f"正文开头\n{_MARKER}\n正文结尾"
    rec = _create_pull_with_body(orig, number=41)
    sent = [c for c in rec.calls if c["method"] == "POST"][-1]["body"]["body"]
    assert sent == orig, "含标记字面量的 body 必须原样透传（不追加、不剥离、不改写）"
    assert sent.count(_MARKER) == 1, "不得追加第二个标记"


# ===========================================================================
# S2: update_pull（PATCH /pulls/{n}）——回填后转发上游的 body 逐字等于入参
# ===========================================================================

def test_update_pull_body_verbatim_no_marker():
    """S2-AC1：PATCH 转发上游的 body 与入参逐字节一致（无标记、无累积）。"""
    _clean()
    orig = "PR 原始描述\n\nMerge Danger: low"
    rec = _update_pull_with_body(orig)
    patches = [c for c in rec.calls if c["method"] == "PATCH"]
    assert patches, "必须发出 PATCH"
    assert patches[-1]["body"]["body"] == orig, \
        f"转发上游的 body 必须与入参逐字节一致，实际：{patches[-1]['body']['body']!r}"
    assert _MARKER not in patches[-1]["body"]["body"]


def test_update_pull_repeated_backfill_no_accumulation():
    """S2-AC2：多轮 update 回写不累积——回取值（纯原文）再回填，逐次逐字节一致。

    复现原症状：旧实现对回写的不含标记 body 每次都补一个标记，
    多轮写操作反复补写（长度逐轮 +28）。
    """
    _clean()
    orig = "PR 原始描述"
    rec1 = _update_pull_with_body(orig)
    sent1 = [c for c in rec1.calls if c["method"] == "PATCH"][-1]["body"]["body"]
    # 模拟回取：迁移后回读值即写入的纯原文 → Agent 把回取值再回填
    readback = sent1
    rec2 = _update_pull_with_body(readback)
    sent2 = [c for c in rec2.calls if c["method"] == "PATCH"][-1]["body"]["body"]
    rec3 = _update_pull_with_body(sent2)
    sent3 = [c for c in rec3.calls if c["method"] == "PATCH"][-1]["body"]["body"]
    assert sent1 == sent2 == sent3 == orig, "多轮回填不得产生累积追加"
    assert len(sent3) == len(orig), "多轮回填不得变长（28 字符标记逐轮累积即回归）"


# ===========================================================================
# S3: CLI 路径（/api/git-repo 网关端点）——Agent 实际调用面逐字节一致
# ===========================================================================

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
    """S3a：CLI POST /pulls 转发上游的 body 与入参逐字节一致。"""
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
    """S3b：CLI PATCH /pulls/{n} 转发上游的 body 与入参逐字节一致（多轮不累积）。"""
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


# ===========================================================================
# S4: 对账兼容——outbound_ledger 对存量带标记正文的剥离口径不回归
# ===========================================================================

def test_outbound_ledger_strip_marker_keeps_legacy_reconciliation():
    """S4：存量带标记正文（#372 §30 时期写入的 PR body）在指纹计算中仍被正确剥离。

    content_hash_md5(带标记存量正文) == content_hash_md5(纯原文)——
    存量 PR 编辑回声的编号+指纹双命中判定不受本改动影响。
    """
    plain = "存量 PR 正文"
    legacy = f"存量 PR 正文\n{_MARKER}"
    assert ol.strip_marker(legacy) == plain, "strip_marker 须剥离标记与残留换行"
    assert ol.content_hash_md5(legacy) == ol.content_hash_md5(plain), \
        "存量带标记正文与新写入纯原文必须算出同一指纹（对账两侧同构）"
    # 纯原文（迁移后写入形态）剥离后仍是自身：读侧回流 GitCode 净化形态同构
    assert ol.strip_marker(plain) == plain
    assert ol.content_hash_md5(plain) == ol.content_hash_md5(plain)


# ===========================================================================
# S5: 范围边界——issues 写面行为不变（防止顺手改掉同族写点）
# ===========================================================================

def test_issues_write_points_keep_current_contract():
    """S5：create_issue / update_issue 仍按当前口径追加标记（#4331/#3598 独立跟踪）。

    本 Issue 仅覆盖 pulls create/update 的 body 一致性；issues 写面的标记
    行为属同族不同写入面，不在本次改动范围——用 inspect 守卫防止越界修改。
    """
    import inspect
    for fn_name, fn in [("create_issue", gra.create_issue),
                        ("update_issue", gra.update_issue)]:
        src = inspect.getsource(fn)
        assert _MARKER in src, (
            f"{fn_name} 不在 #4439 范围（issues 写面由 #4331/#3598 跟踪），"
            f"不得顺手移除其标记行为"
        )
    # 评论写点同样不在范围（#4289/#4060 跟踪）
    assert _MARKER in inspect.getsource(gra.create_pull_comment), (
        "create_pull_comment 评论写点不在 #4439 范围（#4289/#4060 跟踪），不得顺手移除"
    )
