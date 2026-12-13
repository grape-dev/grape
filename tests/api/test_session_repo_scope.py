"""会话 token 仓库作用域（场景关联仓建单权限）单测。

覆盖：
- 模式开关（off/shadow/enforce）与「只开建单+评论+读」的能力集；
- 授权集合 = 会话仓 ∪ 当前任务场景 linked_repos；
- chat 会话 token / 接管 token / API Key 不在本机制内（行为不变）；
- 判定链失败 fail-closed（只剩会话仓）；
- 源码级守卫：git-repo 全部写端点都挂了能力闸（防止以后新增写端点漏挂）。
"""
from __future__ import annotations

import inspect

import pytest
from fastapi import HTTPException

from src.api import git_repo_api as api
from src.api import session_repo_scope as srs

SESSION_REPO = "gitcode:o/main"
LINKED_REPO = "gitcode:o/skills"
OTHER_REPO = "gitcode:o/unknown"


def _user(**over):
    base = {"auth_type": "session_token", "agent_type": "coding",
            "repo_key": SESSION_REPO, "session_key": "task-1"}
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    srs.reset_scope_cache()
    monkeypatch.setenv(srs.ENV_MODE, srs.MODE_OFF)
    yield
    srs.reset_scope_cache()


def _stub_chain(monkeypatch, linked=(LINKED_REPO,), scene="scene-1", issue="#7"):
    """把判定链的三段数据源换成固定值（不打 DB），并记录调用次数。"""
    calls = {"issue": 0, "scene": 0, "linked": 0}

    def _issue(_key):
        calls["issue"] += 1
        return issue

    def _scene(_repo, _issue_id):
        calls["scene"] += 1
        return scene

    def _linked(_scene_id, _repo):
        calls["linked"] += 1
        return list(linked)

    monkeypatch.setattr(srs, "_issue_id_for_session", _issue)
    monkeypatch.setattr(srs, "_scene_id_for", _scene)
    monkeypatch.setattr(srs, "_linked_repo_keys", _linked)
    return calls


def _mode(monkeypatch, mode):
    monkeypatch.setenv(srs.ENV_MODE, mode)


# ───────────── 模式与能力集 ─────────────

def test_linked_allowed_capabilities_are_read_issue_create_comment_and_task_pr_update():
    assert srs.LINKED_ALLOWED_CAPABILITIES == {
        srs.CAP_READ, srs.CAP_ISSUES_CREATE, srs.CAP_ISSUES_COMMENT, srs.CAP_PULLS_UPDATE}
    assert srs.CAP_PULLS_WRITE not in srs.LINKED_ALLOWED_CAPABILITIES


def test_off_mode_keeps_current_behaviour(monkeypatch):
    _stub_chain(monkeypatch)
    srs.check_session_repo_scope(_user(), OTHER_REPO)          # 不抛
    srs.check_session_capability(_user(), OTHER_REPO, srs.CAP_PULLS_WRITE)


def test_shadow_mode_logs_but_does_not_block(monkeypatch, caplog):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_SHADOW)
    with caplog.at_level("WARNING"):
        srs.check_session_repo_scope(_user(), OTHER_REPO)
        srs.check_session_capability(_user(), LINKED_REPO, srs.CAP_PULLS_WRITE)
    text = caplog.text
    assert "would_deny" in text
    assert OTHER_REPO in text and LINKED_REPO in text


# ───────────── 授权集合判定 ─────────────

def test_session_repo_always_allowed(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(), SESSION_REPO)
    srs.check_session_capability(_user(), SESSION_REPO, srs.CAP_PULLS_WRITE)


def test_linked_repo_read_and_create_and_comment_allowed(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(), LINKED_REPO)
    srs.check_session_capability(_user(), LINKED_REPO, srs.CAP_ISSUES_CREATE)
    srs.check_session_capability(_user(), LINKED_REPO, srs.CAP_ISSUES_COMMENT)


def test_linked_repo_allows_task_pr_field_update(monkeypatch):
    """字段受限的 PR 更新（pulls:update）在关联仓放行；整体 pulls:write 仍拒绝。

    归属与字段面由 `pulls update` 端点在同一请求内收口，能力闸只回答这一步是否登记。
    """
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_capability(_user(), LINKED_REPO, srs.CAP_PULLS_UPDATE)
    with pytest.raises(HTTPException):
        srs.check_session_capability(_user(), LINKED_REPO, srs.CAP_PULLS_WRITE)


def test_linked_repo_other_capabilities_denied(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    with pytest.raises(HTTPException) as ei:
        srs.check_session_capability(_user(), LINKED_REPO, srs.CAP_PULLS_WRITE)
    detail = ei.value.detail
    assert ei.value.status_code == 403
    assert detail["error_code"] == srs.ERROR_CODE
    assert detail["reason"] == srs.REASON_CAPABILITY_NOT_ALLOWED
    assert detail["capability"] == srs.CAP_PULLS_WRITE
    assert SESSION_REPO in detail["allowed"] and LINKED_REPO in detail["allowed"]


def test_repo_out_of_scope_denied_with_allow_list(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    with pytest.raises(HTTPException) as ei:
        srs.check_session_repo_scope(_user(), OTHER_REPO)
    detail = ei.value.detail
    assert detail["reason"] == srs.REASON_REPO_OUT_OF_SCOPE
    assert detail["target_repo"] == OTHER_REPO
    assert set(detail["allowed"]) == {SESSION_REPO, LINKED_REPO}
    assert "message" in detail


def test_linked_repo_can_be_nested_under_other_provider(monkeypatch):
    _stub_chain(monkeypatch, linked=("github:o/skills",))
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_capability(_user(), "github:o/skills", srs.CAP_ISSUES_CREATE)


def test_session_repo_not_duplicated_in_allowed_list(monkeypatch):
    """场景里把会话仓自己也配进 linked_repos 时，不重复出现在 allowed 里。"""
    _stub_chain(monkeypatch, linked=(SESSION_REPO, LINKED_REPO))
    _mode(monkeypatch, srs.MODE_ENFORCE)
    with pytest.raises(HTTPException) as ei:
        srs.check_session_repo_scope(_user(), OTHER_REPO)
    allowed = ei.value.detail["allowed"]
    assert allowed.count(SESSION_REPO) == 1


# ───────────── 不在本机制的凭证类型 ─────────────

def test_chat_session_token_untouched(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(agent_type="chat"), OTHER_REPO)
    srs.check_session_capability(_user(agent_type="chat"), LINKED_REPO, srs.CAP_PULLS_WRITE)


def test_takeover_and_api_key_untouched(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(auth_type="takeover"), OTHER_REPO)
    srs.check_session_repo_scope(_user(auth_type="api_key"), OTHER_REPO)
    srs.check_session_repo_scope(_user(auth_type="jwt"), OTHER_REPO)


def test_token_without_repo_key_is_untouched(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(repo_key=""), OTHER_REPO)


# ───────────── 解析失败 fail-closed / 缓存 ─────────────

def test_resolution_failure_fails_closed_to_session_repo(monkeypatch):
    def _boom(_key):
        raise RuntimeError("runtime db down")

    monkeypatch.setattr(srs, "_issue_id_for_session", _boom)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(), SESSION_REPO)      # 会话仓仍放行
    with pytest.raises(HTTPException):
        srs.check_session_repo_scope(_user(), LINKED_REPO)   # 解析不到 → 关联仓也不认


def test_no_scene_means_no_linked_repos(monkeypatch):
    _stub_chain(monkeypatch, linked=(LINKED_REPO,), scene="")
    _mode(monkeypatch, srs.MODE_ENFORCE)
    with pytest.raises(HTTPException):
        srs.check_session_repo_scope(_user(), LINKED_REPO)


def test_scope_resolution_is_cached(monkeypatch):
    calls = _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    for _ in range(3):
        srs.check_session_repo_scope(_user(), LINKED_REPO)
    assert calls["issue"] == 1 and calls["linked"] == 1


def test_cache_reset_forces_recompute(monkeypatch):
    calls = _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(), LINKED_REPO)
    srs.reset_scope_cache()
    srs.check_session_repo_scope(_user(), LINKED_REPO)
    assert calls["issue"] == 2


# ───────────── 源码级守卫 ─────────────

_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def test_every_mutating_git_repo_route_has_capability_guard():
    missing = []
    for route in api.router.routes:
        methods = set(getattr(route, "methods", None) or set())
        if not methods & _MUTATING:
            continue
        source = inspect.getsource(route.endpoint)
        if "_capability_guard(" not in source:
            missing.append(f"{sorted(methods)} {route.path}")
    assert not missing, "git-repo 写端点缺少能力闸（关联仓会被放行）：" + ", ".join(missing)


def test_issue_id_attribution_only_accepts_numeric_ids(monkeypatch):
    """agent_tasks.issue_id 混入非 Issue 标识（autopilot-v）时不得当成 Issue 号。"""
    cases = {"7": "#7", "#7": "#7", "#pr_12_scene-x": "", "autopilot-av": "", "": ""}
    for raw, expected in cases.items():
        # patch runtime 域公共只读口（模块内是函数内 import，故替换模块属性）
        import src.domains.runtime.public as rtpub
        monkeypatch.setattr(rtpub, "task_attribution_row_any", lambda _sid, _raw=raw: ("rk", "coding", 1, 0, _raw))
        assert srs._issue_id_for_session("t-x") == expected, raw


def test_repo_token_enforces_scope_for_session_token():
    source = inspect.getsource(api._repo_token)
    assert "check_session_repo_scope(" in source


def test_capability_guard_wires_provider_repo_key(monkeypatch):
    """`_capability_guard` 把 provider:owner/repo 作为作用域键（防前缀漂移），并拦未授权能力。"""
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    with pytest.raises(HTTPException) as ei:
        api._capability_guard("o", "skills", _user(), "gitcode", srs.CAP_PULLS_WRITE)
    assert ei.value.detail["target_repo"] == "gitcode:o/skills"


def test_capability_guard_allows_issue_create_on_linked(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    api._capability_guard("o", "skills", _user(), "gitcode", srs.CAP_ISSUES_CREATE)

# ─────────────────── off 档零成本：读侧不得进判定链、不得污染 shadow ───────────────────

def test_off_mode_read_side_does_not_resolve_or_count(monkeypatch):
    """默认 off：allowed_repo_keys 必须在判定链之前早退（0 次解析、0 次 shadow 计数）。"""
    calls = _stub_chain(monkeypatch)
    counted = []
    monkeypatch.setattr(srs, "record_shadow_denied", lambda *a: counted.append(a))
    _mode(monkeypatch, srs.MODE_OFF)
    assert srs.allowed_repo_keys(_user()) == []
    assert calls == {"issue": 0, "scene": 0, "linked": 0}
    assert counted == []


def test_shadow_mode_read_side_counts_but_returns_empty(monkeypatch):
    calls = _stub_chain(monkeypatch)
    counted = []
    monkeypatch.setattr(srs, "record_shadow_denied", lambda cap, reason: counted.append((cap, reason)))
    _mode(monkeypatch, srs.MODE_SHADOW)
    assert srs.allowed_repo_keys(_user()) == []
    assert calls["issue"] == 1 and calls["scene"] == 1
    assert counted == [(srs.CAP_READ, "linked_read_would_be_allowed")]


def test_enforce_mode_read_side_returns_allowed_set(monkeypatch):
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    assert srs.allowed_repo_keys(_user()) == [SESSION_REPO, LINKED_REPO]


# ─────────────────── 残留授权面（chat / 无 repo_key）必须可观测且口径固定 ───────────────────

def test_bypass_channels_are_counted_and_documented(monkeypatch):
    """chat token 与无 repo_key 的历史 tk_：行为保持现状，但必须被计数（切 enforce 前看量级）。"""
    counted = []
    monkeypatch.setattr(srs, "record_bypass", lambda reason: counted.append(reason))
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)

    chat = _user(agent_type="chat", username="someone")
    legacy = _user(repo_key="", session_key="old-task")

    assert srs.bypass_reason(chat) == "chat_agent"
    assert srs.bypass_reason(legacy) == "token_without_repo_key"
    assert srs.bypass_reason(_user()) == ""
    assert srs.bypass_reason({"auth_type": "api_key"}) == ""

    # 行为不变：两者在 enforce 下仍不被本机制拦（当前放着，量级靠计数观测）
    srs.check_session_repo_scope(chat, OTHER_REPO)
    srs.check_session_repo_scope(legacy, OTHER_REPO)
    assert counted == ["chat_agent", "token_without_repo_key"]


def test_bypass_not_counted_in_off_mode(monkeypatch):
    counted = []
    monkeypatch.setattr(srs, "record_bypass", lambda reason: counted.append(reason))
    _mode(monkeypatch, srs.MODE_OFF)
    srs.check_session_repo_scope(_user(agent_type="chat"), OTHER_REPO)
    assert counted == []


# ─────────────────── 缓存参数可配（B2：默认值的来源写在注释里） ───────────────────

def test_cache_bounds_are_env_tunable(monkeypatch):
    monkeypatch.delenv(srs.ENV_CACHE_MAX, raising=False)
    assert srs._cache_max() == srs.DEFAULT_CACHE_MAX
    monkeypatch.setenv(srs.ENV_CACHE_MAX, "64")
    assert srs._cache_max() == 64
    monkeypatch.setenv(srs.ENV_CACHE_MAX, "1")          # 下界保护
    assert srs._cache_max() == srs.MIN_CACHE_MAX
    monkeypatch.setenv(srs.ENV_CACHE_MAX, "abc")        # 误配回落默认
    assert srs._cache_max() == srs.DEFAULT_CACHE_MAX
    monkeypatch.setenv(srs.ENV_CACHE_TTL, "0")
    assert srs._cache_ttl() == 0.0


# ─────────────────── 解析失败：可观测、不缓存、不放大成放行 ───────────────────

def _expect_403(fn):
    with pytest.raises(HTTPException) as ei:
        fn()
    assert ei.value.status_code == 403
    return ei.value.detail


def test_resolve_failure_is_counted_and_not_cached(monkeypatch):
    """场景库抖动 → 只剩会话仓，但要计数且不能把这结果钉在缓存里。"""
    attempts = []

    def _boom(session_key):
        attempts.append(session_key)
        raise RuntimeError("scene db timeout")

    monkeypatch.setattr(srs, "_issue_id_for_session", _boom)
    failed = []
    monkeypatch.setattr(srs, "record_resolve_failed", lambda reason: failed.append(reason))
    _mode(monkeypatch, srs.MODE_ENFORCE)

    assert srs.allowed_repo_keys(_user()) == [SESSION_REPO]
    assert srs.allowed_repo_keys(_user()) == [SESSION_REPO]
    assert len(attempts) == 2, "解析失败的结果不得进缓存（否则抖动会被钉住整个 TTL）"
    assert failed == ["resolve_error", "resolve_error"]


def test_resolve_failure_denies_linked_repo(monkeypatch):
    monkeypatch.setattr(srs, "_issue_id_for_session", lambda sk: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(srs, "record_resolve_failed", lambda reason: None)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    detail = _expect_403(lambda: srs.check_session_repo_scope(_user(), LINKED_REPO))
    assert detail["error_code"] == srs.ERROR_CODE
    assert detail["target_repo"] == LINKED_REPO


def test_resolve_failure_keeps_session_repo_allowed(monkeypatch):
    """会话仓由 token 行逐请求校验，与场景解析无关：解析失败不影响本仓。"""
    monkeypatch.setattr(srs, "_issue_id_for_session", lambda sk: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(srs, "record_resolve_failed", lambda reason: None)
    monkeypatch.setattr(srs, "record_denied", lambda *a: (_ for _ in ()).throw(AssertionError("不应拒绝本仓")))
    _mode(monkeypatch, srs.MODE_ENFORCE)
    srs.check_session_repo_scope(_user(), SESSION_REPO)


# ─────────────── git 传输层：关联仓 push 必须是写通道里被拒的一员 ───────────────

def test_repo_push_capability_is_not_granted_to_linked_repos(monkeypatch):
    assert srs.CAP_REPO_PUSH not in srs.LINKED_ALLOWED_CAPABILITIES
    _stub_chain(monkeypatch)
    _mode(monkeypatch, srs.MODE_ENFORCE)
    detail = _expect_403(lambda: srs.check_session_capability(_user(), LINKED_REPO, srs.CAP_REPO_PUSH))
    assert detail["capability"] == srs.CAP_REPO_PUSH
    assert detail["reason"] == srs.REASON_CAPABILITY_NOT_ALLOWED


def test_session_repo_push_stays_allowed():
    monkeypatch = pytest.MonkeyPatch()
    try:
        _mode(monkeypatch, srs.MODE_ENFORCE)
        # 会话仓不受能力闸限制（保持既有全能力）
        srs.check_session_capability(_user(), SESSION_REPO, srs.CAP_REPO_PUSH)
    finally:
        monkeypatch.undo()


def test_git_proxy_gates_receive_pack_before_upstream():
    """源级守卫：git_proxy 的 receive-pack 必须在换取上游凭据之前过能力闸。"""
    import inspect

    from src.api import git_proxy as gp

    src = inspect.getsource(gp._proxy)
    assert "git-receive-pack" in src and "check_session_capability" in src
    gate = src.index("check_session_capability(user, repo_key, CAP_REPO_PUSH)")
    assert gate < src.index("_repo_token("), "能力闸必须在上游凭据之前"


def test_cache_max_upper_clamp_uses_named_bound(monkeypatch):
    monkeypatch.setenv(srs.ENV_CACHE_MAX, "999999999")
    assert srs._cache_max() == srs.MAX_CACHE_MAX


def test_metrics_capability_enum_covers_git_push():
    """I1：git:push 拒绝必须能单独统计，不能塌进 other。"""
    from src.kernel import session_scope_metrics as m

    assert "git:push" in m.CAPABILITIES
    assert m._bounded("git:push", m.CAPABILITIES) == "git:push"
