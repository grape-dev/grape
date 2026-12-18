"""集成验证：用真实测试库数据驱动「会话 token 作用域 + 关联仓建单」全链路。

与 `test_session_repo_scope.py`（判定函数单测）互补：这里**不打桩判定链**，
而是往测试库真实写入

    devops_pipeline_scene(场景 + linked_repos)
    issue(scene_id)          ← set_issue_scene 写入
    agent_tasks(id=session_key, issue_id)
    session_api_tokens(tk_ 明文 sha256)

再直接调用 git-repo 端点函数（与线上同一条 `_repo_token` / `_capability_guard` 路径），
只把**上游 VCS 调用**（`_vcs_req`）和**凭据解析**打桩，从而可以断言：

- 允许的请求真的走到上游（拿到 200，上游被调用一次）；
- 拒绝的请求在上游之前就被 403 拦住（上游调用数不变）——这是"收口"是否真的收住的关键。
"""
from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from src.api import git_repo_api as api
from src.api import session_repo_scope as srs

SESSION_REPO = "gitcode:demo/main"
LINKED_REPO = "gitcode:demo/skills"
OTHER_REPO = "gitcode:demo/other"
SCENE = "scene-link-int"


def _db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _cleanup(monkeypatch):
    db, lock = _db()
    with lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (SCENE,)),
            ("DELETE FROM agent_tasks WHERE id='task-int-1'", ()),
            ("DELETE FROM session_api_tokens WHERE session_key='task-int-1'", ()),
            ("DELETE FROM issue WHERE repo_key=? AND issue_number=7", (SESSION_REPO,)),
        ):
            try:
                c.execute(sql, args)
            except Exception:  # noqa: BLE001,S110 - cleanup may hit older schemas
                pass
        db.commit()


@pytest.fixture
def env(monkeypatch):
    """铺设一套真实数据；yield 出 (user, upstream_calls)。"""
    _cleanup(monkeypatch)
    # Issue #6911 新增「同会话成功写事件」来源：同文件先前的放行用例会在台账留下
    # PR #1 写行，令后续「外来 PR」用例误放行；本组用例隔离该来源，继续只验证
    # #6383 的三条归属信号。
    from src.kernel import outbound_ledger as _ol
    monkeypatch.setattr(_ol, "session_touched_pr", lambda *a, **k: False)
    db, lock = _db()
    with lock:
        c = db.cursor()
        _cols = {r[1] for r in c.execute("PRAGMA table_info(devops_pipeline_scene)").fetchall()}
        linked_col = "linked_repos" if "linked_repos" in _cols else "advanced_options"
        payload = json.dumps([{"repo_key": LINKED_REPO, "branch": "main"}], ensure_ascii=False)
        if linked_col == "linked_repos":
            c.execute(
                "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, linked_repos) "
                "VALUES (?,?,?,?,1,?)", (SCENE, "关联仓验证场景", SESSION_REPO, "[]", payload))
        else:  # 老库无独立列时写 advanced_options
            c.execute(
                "INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active, advanced_options) "
                "VALUES (?,?,?,?,1,?)",
                (SCENE, "关联仓验证场景", SESSION_REPO, "[]", json.dumps({"linked_repos": json.loads(payload)})))
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key, agent_type, issue_id) "
                  "VALUES ('task-int-1','sess-1',1,'{}',?, 'coding', '#7')", (SESSION_REPO,))
        db.commit()

    # 场景绑定到 issue（走正式写口，避免手搓 issue 行）
    from src.api.session_store import set_issue_scene
    set_issue_scene(SESSION_REPO, "#7", SCENE)

    # 真实签发会话 token（明文只在这里出现，落库是 sha256）
    from src.kernel.auth_sdk.auth_token import issue_session_token
    token = issue_session_token(session_key="task-int-1", repo_key=SESSION_REPO, agent_type="coding")
    user = {"id": "0", "username": "", "token": token, "token_type": "session_token",
            "auth_type": "session_token", "session_key": "task-int-1",
            "repo_key": SESSION_REPO, "agent_type": "coding"}

    # 上游 VCS 与凭据解析打桩（只打这两处，判定链全真）
    calls: list[tuple] = []

    def _fake_vcs(provider, method, url, token_, payload=None, *a, **k):
        calls.append((method, url))
        return {"number": 1, "id": 1, "title": "mock", "body": "mock", "state": "open"}

    # 用**真实 provider 模块**（_vcs_url 需要 API_BASE/repo_segment 等契约常量），
    # 只把凭据函数换成固定值——判定链和 URL 组装全走真代码。
    _real_mod = api._provider_module("gitcode")
    assert _real_mod is not None
    monkeypatch.setattr(_real_mod, "bot_token", lambda rk: "BOT-TOKEN")
    monkeypatch.setattr(_real_mod, "user_token", lambda username, uid: "USER-TOKEN")
    monkeypatch.setattr(api, "_vcs_req", _fake_vcs)
    import src.kernel.token_service as ts
    monkeypatch.setattr(ts, "get_bot_identity_token", lambda rk: "BOT-TOKEN")
    srs.reset_scope_cache()
    try:
        yield user, calls
    finally:
        srs.reset_scope_cache()
        _cleanup(monkeypatch)


def _call(fn, *args, **kwargs):
    """执行端点函数，返回 (status, detail)。403/HTTPException 转成 (403, detail)。"""
    try:
        fn(*args, **kwargs)
        return 200, None
    except HTTPException as exc:
        return exc.status_code, exc.detail


def _mode(monkeypatch, mode):
    monkeypatch.setenv(srs.ENV_MODE, mode)
    srs.reset_scope_cache()


# ───────────────────────── off：行为与改造前一致 ─────────────────────────

def test_off_mode_keeps_cross_repo_writes_working(monkeypatch, env):
    """默认 off：连非关联仓建单都照旧放行（证明开关不改现状）。"""
    user, calls = env
    _mode(monkeypatch, srs.MODE_OFF)
    before = len(calls)
    status, _ = _call(api.create_issue, "demo", "other", api.IssueCreateBody(title="t"), user, "gitcode")
    assert status == 200 and len(calls) == before + 1


# ───────────────────────── enforce：本仓不受影响 ─────────────────────────

def test_enforce_own_repo_all_capabilities_unchanged(monkeypatch, env):
    user, calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    cases = [
        ("read", lambda: api.get_repo_info("demo", "main", user, "gitcode")),
        ("issue create", lambda: api.create_issue("demo", "main", api.IssueCreateBody(title="t"), user, "gitcode")),
        ("issue comment", lambda: api.create_issue_comment("demo", "main", 7, api.CommentBody(body="c"), user, "gitcode")),
        ("pull create", lambda: api.create_pull("demo", "main", api.PRCreateBody(title="p"), user, "gitcode")),
        # 会话 token 对 Issue 正文只能追加（_agent_issue_body_append_only），元数据更新不受限
        ("issue update", lambda: api.update_issue("demo", "main", 7, api.IssueUpdateBody(labels=["triage"]), user, "gitcode")),
        ("label create", lambda: api.create_label("demo", "main", api.LabelCreateBody(name="l"), user, "gitcode")),
    ]
    for name, fn in cases:
        before = len(calls)
        status, detail = _call(fn)
        assert status == 200, f"{name} 应放行: {status} {detail}"
        assert len(calls) > before, f"{name} 应真的打到上游"


# ───────────────────────── enforce：关联仓只开建单/评论/读与本任务 PR 字段更新 ─────────────────────────

def test_enforce_linked_repo_allows_read_create_comment(monkeypatch, env):
    user, calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    for name, fn in (
        ("read", lambda: api.get_repo_info("demo", "skills", user, "gitcode")),
        ("lgit list issues", lambda: api.list_issues("demo", "skills", user=user, p="gitcode")),
        ("create issue", lambda: api.create_issue(
            "demo", "skills", api.IssueCreateBody(title="bug in linked repo"), user, "gitcode")),
        ("comment", lambda: api.create_issue_comment(
            "demo", "skills", 7, api.CommentBody(body="c"), user, "gitcode")),
    ):
        before = len(calls)
        status, detail = _call(fn)
        assert status == 200, f"关联仓 {name} 应放行: {status} {detail}"
        assert len(calls) > before, f"关联仓 {name} 应真的打到上游"


def test_enforce_linked_repo_denies_other_writes_before_upstream(monkeypatch, env):
    user, calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    cases = [
        ("pull create", lambda: api.create_pull("demo", "skills", api.PRCreateBody(title="p"), user, "gitcode"),
         srs.CAP_PULLS_WRITE),
        ("issue update", lambda: api.update_issue("demo", "skills", 7, api.IssueUpdateBody(body="b"), user, "gitcode"),
         srs.CAP_ISSUES_UPDATE),
        ("issue close", lambda: api.close_issue("demo", "skills", 7, user, "gitcode"),
         srs.CAP_ISSUES_UPDATE),
        ("label create", lambda: api.create_label("demo", "skills", api.LabelCreateBody(name="l"), user, "gitcode"),
         srs.CAP_LABELS_WRITE),
        ("milestone create", lambda: api.create_milestone(
            "demo", "skills", api.MilestoneCreateBody(title="m", due_on="2026-12-31"), user, "gitcode"),
         srs.CAP_MILESTONES_WRITE),
        ("pull merge", lambda: api.merge_pull("demo", "skills", 3, None, user, "gitcode"),
         srs.CAP_PULLS_WRITE),
        ("pull comment", lambda: api.create_pull_comment(
            "demo", "skills", 3, api.CommentBody(body="c"), user, "gitcode"), srs.CAP_PULLS_COMMENT),
        ("artifacts clean", lambda: api.clean_issue_artifacts_endpoint(
            "demo", "skills", 7, None, user, "gitcode"), srs.CAP_ARTIFACTS_CLEAN),
    ]
    for name, fn, cap in cases:
        before = len(calls)
        status, detail = _call(fn)
        assert status == 403, f"关联仓 {name} 应拒绝: {status}"
        assert detail["error_code"] == srs.ERROR_CODE
        assert detail["reason"] == srs.REASON_CAPABILITY_NOT_ALLOWED
        assert detail["capability"] == cap
        assert len(calls) == before, f"关联仓 {name} 被拒后不得触达上游"


# ───────────────────────── enforce：关联仓放行本任务 PR 的 title/body ─────────────────────────

def _wire_linked_pull_update(monkeypatch, pr_detail):
    """关联仓 `pulls update` 接线：只 stub 上游 IO 与凭据解析。

    能力闸、字段白名单、归属判定全部真执行——本组用例证明放行与拒绝都在同一请求内收口。
    """
    calls: list[tuple] = []

    def _fake_vcs(provider, method, url, token_, payload=None, *a, **k):
        calls.append((method, url))
        if method == "GET":
            return dict(pr_detail)
        return {"number": 1, "title": (payload or {}).get("title", ""),
                "body": (payload or {}).get("body", "")}

    monkeypatch.setattr(api, "_vcs_req", _fake_vcs)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(api, "_pr_origin_task", lambda *a, **k: "")
    return calls


def test_enforce_linked_repo_allows_own_task_pr_title_update(monkeypatch, env):
    """本任务 PR（显式关联 Issue #7）：关联仓 title 更新放行并真的打到上游。

    A9 后归属只认权威信号（显式 `issues` 关联 / 台账 `origin_task`），分支名仅会话仓保留。
    """
    user, _ = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    calls = _wire_linked_pull_update(
        monkeypatch, {"number": 1, "issues": [{"number": 7}],
                      "head": {"ref": "feat/issue-7"}})
    status, detail = _call(api.update_pull, "demo", "skills", 1,
                           api.PRUpdateBody(title="fix: #7 校正标题"), user, "gitcode")
    assert status == 200, detail
    assert len([c for c in calls if c[0] == "PATCH"]) == 1


def test_enforce_linked_repo_branch_name_is_not_ownership(monkeypatch, env):
    """A9：关联仓不再采信 head 分支名兜底——撞号 `feat/issue-7` 也算外来 PR。"""
    user, _ = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    calls = _wire_linked_pull_update(
        monkeypatch, {"number": 1, "issues": [], "head": {"ref": "feat/issue-7"}})
    status, detail = _call(api.update_pull, "demo", "skills", 1,
                           api.PRUpdateBody(title="fix: #7 校正标题"), user, "gitcode")
    assert status == 403 and detail["error_code"] == "session_token_scope_denied"
    assert [c for c in calls if c[0] == "PATCH"] == []


def test_enforce_linked_repo_detail_unavailable_fails_closed(monkeypatch, env):
    """A9：上游 PR 详情取不到 → fail-closed 403（pr_ownership_unverifiable），零补丁。"""
    user, _ = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    calls = []

    def _fake_vcs(provider, method, url, token_, payload=None, *a, **k):
        calls.append((method, url))
        if method == "GET":
            raise RuntimeError("upstream 502")
        return {}

    monkeypatch.setattr(api, "_vcs_req", _fake_vcs)
    monkeypatch.setattr(api, "_repo_token", lambda *a, **k: "BOT")
    monkeypatch.setattr(api, "_pr_origin_task", lambda *a, **k: "")
    status, detail = _call(api.update_pull, "demo", "skills", 1,
                           api.PRUpdateBody(title="fix: #7 校正标题"), user, "gitcode")
    assert status == 403, detail
    assert detail.get("reason") == "pr_ownership_unverifiable", detail
    assert [c for c in calls if c[0] == "PATCH"] == []


def test_enforce_linked_repo_denies_foreign_pr_update(monkeypatch, env):
    """归属三信号皆无（关联 Issue/台账/任务分支）→ 403，零上游 PATCH。"""
    user, _ = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    calls = _wire_linked_pull_update(
        monkeypatch, {"number": 1, "issues": [], "head": {"ref": "main"}})
    status, detail = _call(api.update_pull, "demo", "skills", 1,
                           api.PRUpdateBody(body="外部 PR 正文"), user, "gitcode")
    assert status == 403 and detail["error_code"] == "session_token_scope_denied"
    assert [c for c in calls if c[0] == "PATCH"] == []


def test_enforce_linked_repo_denies_out_of_face_field(monkeypatch, env):
    """越界字段（state）仍在字段白名单处 403，且在取 PR 详情之前。"""
    user, _ = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    calls = _wire_linked_pull_update(
        monkeypatch, {"number": 1, "issues": [{"number": 7}], "head": {"ref": "feat/issue-7"}})
    status, detail = _call(api.update_pull, "demo", "skills", 1,
                           api.PRUpdateBody(title="x", state="closed"), user, "gitcode")
    assert status == 403 and detail["error_code"] == "session_token_scope_denied"
    assert calls == []


# ───────────────────────── enforce：非关联仓全拒 ─────────────────────────

def test_enforce_other_repo_denied_without_upstream(monkeypatch, env):
    user, calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    for name, fn in (
        ("read", lambda: api.get_repo_info("demo", "other", user, "gitcode")),
        ("create issue", lambda: api.create_issue("demo", "other", api.IssueCreateBody(title="t"), user, "gitcode")),
        ("comment", lambda: api.create_issue_comment("demo", "other", 1, api.CommentBody(body="c"), user, "gitcode")),
    ):
        before = len(calls)
        status, detail = _call(fn)
        assert status == 403, name
        assert detail["reason"] == srs.REASON_REPO_OUT_OF_SCOPE
        assert set(detail["allowed"]) == {SESSION_REPO, LINKED_REPO}
        assert len(calls) == before, f"{name} 被拒后不得触达上游"


# ───────────────────────── 数据形态变化 ─────────────────────────

def test_scene_without_linked_repos_rejects_linked_repo(monkeypatch, env):
    user, _calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    from src.api.session_store import set_issue_scene
    set_issue_scene(SESSION_REPO, "#7", "scene-empty-int")
    db, lock = _db()
    with lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-empty-int'")
        c.execute("INSERT INTO devops_pipeline_scene (scene_id, name, repo_key, nodes_json, is_active) "
                  "VALUES ('scene-empty-int','无关联仓',?,'[]',1)", (SESSION_REPO,))
        db.commit()
    srs.reset_scope_cache()
    try:
        status, detail = _call(lambda: api.get_repo_info("demo", "skills", user, "gitcode"))
        assert status == 403 and detail["reason"] == srs.REASON_REPO_OUT_OF_SCOPE
    finally:
        with lock:
            c = db.cursor()
            c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id='scene-empty-int'")
            db.commit()
        set_issue_scene(SESSION_REPO, "#7", SCENE)


def test_issue_without_scene_rejects_linked_repo(monkeypatch, env):
    user, _calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    from src.api.session_store import set_issue_scene
    set_issue_scene(SESSION_REPO, "#7", "")
    srs.reset_scope_cache()
    status, detail = _call(lambda: api.get_repo_info("demo", "skills", user, "gitcode"))
    assert status == 403 and detail["reason"] == srs.REASON_REPO_OUT_OF_SCOPE
    set_issue_scene(SESSION_REPO, "#7", SCENE)


# ───────────────────────── shadow / chat 不改行为 ─────────────────────────

def test_shadow_allows_but_logs(monkeypatch, env, caplog):
    user, calls = env
    _mode(monkeypatch, srs.MODE_SHADOW)
    before = len(calls)
    with caplog.at_level("WARNING"):
        status, _ = _call(lambda: api.create_issue(
            "demo", "other", api.IssueCreateBody(title="t"), user, "gitcode"))
    assert status == 200 and len(calls) == before + 1
    assert "would_deny" in caplog.text


def test_chat_session_token_unchanged(monkeypatch, env):
    user, calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    chat_user = dict(user, agent_type="chat", username="alice")
    before = len(calls)
    status, detail = _call(lambda: api.get_repo_info("demo", "other", chat_user, "gitcode"))
    assert status == 200, detail
    assert len(calls) == before + 1


# ───────────────────────── 缓存 = 场景变更的生效窗口 ─────────────────────────

def test_read_side_enforcement_matches_write_side(monkeypatch, env):
    """平台 issues API 的读侧口径必须与写侧一致：建单后能回读该关联仓。"""
    user, _calls = env
    from src.domains.runtime.routes.issues import _enforce_session_repo_scope as guard

    _mode(monkeypatch, srs.MODE_OFF)
    with pytest.raises(HTTPException):           # off：历史口径，关联仓不可读
        guard(user, [LINKED_REPO])

    _mode(monkeypatch, srs.MODE_ENFORCE)
    guard(user, [SESSION_REPO])                  # 会话仓照旧
    guard(user, [LINKED_REPO])                   # 场景关联仓：放宽（与建单一致）
    guard(user, ["", LINKED_REPO])
    with pytest.raises(HTTPException):           # 其他仓仍然拦
        guard(user, [OTHER_REPO])

    _mode(monkeypatch, srs.MODE_SHADOW)
    with pytest.raises(HTTPException):           # shadow：结果不变（只记日志）
        guard(user, [LINKED_REPO])

    _mode(monkeypatch, srs.MODE_ENFORCE)
    guard({"auth_type": "api_key", "repo_key": "x:y/z"}, [OTHER_REPO])   # 非会话 token 不管
    with pytest.raises(HTTPException):            # chat：读侧历史口径不变（照样拦）
        guard(dict(user, agent_type="chat"), [OTHER_REPO])


def test_cache_window_and_reset(monkeypatch, env):
    user, _calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    assert _call(lambda: api.get_repo_info("demo", "skills", user, "gitcode"))[0] == 200

    # 场景行被删（模拟配置变更）：缓存 TTL 内仍按旧集合放行
    db, lock = _db()
    with lock:
        c = db.cursor()
        c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id=?", (SCENE,))
        db.commit()
    assert _call(lambda: api.get_repo_info("demo", "skills", user, "gitcode"))[0] == 200

    # 缓存失效后立刻收紧
    srs.reset_scope_cache()
    status, detail = _call(lambda: api.get_repo_info("demo", "skills", user, "gitcode"))
    assert status == 403 and detail["reason"] == srs.REASON_REPO_OUT_OF_SCOPE

def test_legacy_token_without_repo_binding_stays_out_of_scope(monkeypatch, env):
    """边界清单：没有 repo_key 绑定的历史 tk_ 无法判定归属，enforce 下保持放行（有计数可观）。"""
    user, calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)
    legacy = dict(user, repo_key="")
    before = len(calls)
    status, detail = _call(lambda: api.get_repo_info("demo", "other", legacy, "gitcode"))
    assert status == 200, detail
    assert len(calls) == before + 1


# ───────────────────────── 会话仓权威性：撤销即失效、重绑即换仓 ─────────────────────────

def test_session_token_row_is_authoritative_per_request(monkeypatch, env):
    """M1 复核：会话仓不是快照——token 行改绑后同一明文 tk_ 立即按新仓判定；撤销行即失效。"""
    from src.kernel.auth_sdk.auth_token import verify_session_token
    user, calls = env
    token = user["token"]
    db, lock = _db()

    # 1) 改绑：同一明文 token，行里的 repo_key 变了 → 校验结果跟着变
    with lock:
        c = db.cursor()
        c.execute("UPDATE session_api_tokens SET repo_key=? WHERE session_key='task-int-1'", (OTHER_REPO,))
        db.commit()
    info = verify_session_token(token)
    assert info and info["repo_key"] == OTHER_REPO

    # 判定沿用新仓：旧仓成为「非本仓」
    _mode(monkeypatch, srs.MODE_ENFORCE)
    rebound = dict(user, repo_key=info["repo_key"])
    before = len(calls)
    status, detail = _call(lambda: api.get_repo_info("demo", "main", rebound, "gitcode"))
    assert status == 403, "改绑后旧仓必须不再放行"
    assert detail["target_repo"] == SESSION_REPO
    assert len(calls) == before, "拒绝必须在上游之前"

    # 2) 撤销：行删掉 → 明文 token 直接失效（由鉴权层 401，不进入作用域判定）
    with lock:
        c = db.cursor()
        c.execute("DELETE FROM session_api_tokens WHERE session_key='task-int-1'")
        db.commit()
    assert verify_session_token(token) is None


# ───────────────────────── 解析失败：可观测、拒绝关联仓、本仓不受影响 ─────────────────────────

def test_resolve_failure_denies_linked_and_counts(monkeypatch, env):
    user, calls = env
    _mode(monkeypatch, srs.MODE_ENFORCE)

    def _boom(*a, **k):
        raise RuntimeError("scene db timeout")

    import src.domains.runtime.public as rt_pub
    monkeypatch.setattr(rt_pub, "task_attribution_row_any", _boom, raising=False)
    failed = []
    monkeypatch.setattr(srs, "record_resolve_failed", lambda reason: failed.append(reason))
    srs.reset_scope_cache()

    before = len(calls)
    status, _detail = _call(lambda: api.get_repo_info("demo", "skills", user, "gitcode"))
    assert status == 403, "场景库抖动时关联仓必须拒绝（fail-closed）"
    assert len(calls) == before
    assert failed == ["resolve_error"]

    # 本仓不依赖关联仓解析：仍然放行
    status2, _ = _call(lambda: api.get_repo_info("demo", "main", user, "gitcode"))
    assert status2 == 200


# ───────────────── 行为级：关联仓 push 经 git 代理必须 403 且不触上游 ─────────────────

def _proxy_client(monkeypatch, gp, user, upstream):
    """把 gp.router 挂到最小 app 上，只桩「取 token / 取 URL / 上游传输」，判定链全真。"""
    import base64

    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(user))
    monkeypatch.setattr(gp, "_repo_token", lambda owner, repo, u, provider: "UPSTREAM-TOKEN")
    monkeypatch.setattr(gp, "clone_url", lambda rk: f"https://up.example/{rk}")
    monkeypatch.setattr(gp, "clone_auth_header", lambda rk, tok: "Basic UPSTREAM")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(upstream))

    app = FastAPI()
    app.include_router(gp.router)
    cred = base64.b64encode(f"tko:{user['token']}".encode()).decode()
    return TestClient(app), {"Authorization": f"Basic {cred}"}


def test_git_proxy_denies_linked_push_and_allows_own_repo(monkeypatch, env):
    user, _calls = env
    from src.api import git_proxy as gp

    hits = []

    def upstream(request):
        import httpx
        hits.append(request.url.path)
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    client, headers = _proxy_client(monkeypatch, gp, user, upstream)
    _mode(monkeypatch, srs.MODE_ENFORCE)

    # 关联仓 push：403，且一次上游都没打
    r = client.post("/api/git-proxy/demo/skills.git/git-receive-pack", headers=headers, content=b"pack")
    assert r.status_code == 403, r.text
    assert hits == [], "拒绝必须发生在上游之前"

    # 关联仓读（upload-pack）仍然放行：只关写通道，不误伤 fetch
    r2 = client.post("/api/git-proxy/demo/skills.git/git-upload-pack", headers=headers, content=b"want")
    assert r2.status_code == 200, r2.text
    assert len(hits) == 1

    # 本仓 push 不受影响
    r3 = client.post("/api/git-proxy/demo/main.git/git-receive-pack", headers=headers, content=b"pack")
    assert r3.status_code == 200, r3.text
    assert len(hits) == 2
