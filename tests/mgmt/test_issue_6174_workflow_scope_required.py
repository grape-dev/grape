import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import io
import uuid

import pytest

NS = "i6174"
ERR_VERIFICATION_FAILED = "verification-failed"


def _rk(provider: str = "github") -> str:
    return f"{provider}:{NS}/{uuid.uuid4().hex[:8]}"




def test_error_code_is_424_with_actionable_message():
    from src.kernel.credential_errors import (
        CREDENTIAL_ERROR_HTTP_STATUS,
        CREDENTIAL_ERROR_MESSAGES,
        CredentialErrorCode,
        workflow_scope_required_detail,
    )

    code = CredentialErrorCode.WORKFLOW_SCOPE_REQUIRED.value
    assert code == "WORKFLOW_SCOPE_REQUIRED"
    assert CREDENTIAL_ERROR_HTTP_STATUS[code] == 424, "workflow 能力缺失属可自助修复 → 424"
    message = CREDENTIAL_ERROR_MESSAGES[code]
    for token in ("workflow", "PAT", "降级", "重试"):
        assert token in message, f"文案缺关键要素 {token}: {message}"

    detail = workflow_scope_required_detail(
        "GitHub", capability_source="pat", requirement="repo_switch",
        workflow_files=[".github/workflows/ci.yml"])
    assert detail["code"] == 424
    assert detail["error_code"] == "WORKFLOW_SCOPE_REQUIRED"
    assert detail["capability"] == "workflows_write", "能力键=平台卡字段名（单一真源）"
    assert detail["capability_source"] == "pat"
    assert detail["requirement"] == "repo_switch"
    assert detail["workflow_files"] == [".github/workflows/ci.yml"]
    assert detail["do_not_retry"] is True
    assert detail["guide"] and all(isinstance(g, str) and g for g in detail["guide"])


def test_detail_strips_windows_separators_and_caps_file_list():
    from src.kernel.credential_errors import workflow_scope_required_detail

    files = [f".github/workflows/w{i}.yml" for i in range(15)]
    detail = workflow_scope_required_detail("GitHub", workflow_files=files)
    assert detail["workflow_files"] == [f".github/workflows/w{i}.yml" for i in range(10)]
    assert detail["workflow_files_count"] == 15, "计数先于截断：总数不得被展示上限截断"
    assert "15" in detail["message"], "文案必须回报真实文件总数"
    assert "10" in detail["message"], "文案须说明展示上限来源"

    win = workflow_scope_required_detail(
        "GitHub", workflow_files=[".github\\workflows\\ci.yml"])
    assert win["workflow_files"] == [".github/workflows/ci.yml"]




def test_platform_gate_is_card_driven():
    from src.domains.runtime.vcs.platform_card import platform_gates_workflow_write

    assert platform_gates_workflow_write("github") is True, "github 卡 workflows_write=false"
    assert platform_gates_workflow_write("gitcode") is False
    assert platform_gates_workflow_write("gitee") is False
    assert platform_gates_workflow_write("zzz-unregistered") is False
    assert platform_gates_workflow_write("") is False


def test_gate_follows_card_not_platform_name(monkeypatch):
    from types import SimpleNamespace

    from src.domains.runtime.vcs import platform_card as pc

    fake = SimpleNamespace(provider="acme", name="Acme", workflows_write=False)
    monkeypatch.setattr(pc, "get_platform_card",
                        lambda provider: fake if provider == "acme" else None)
    assert pc.platform_gates_workflow_write("acme") is True


def test_gate_read_failure_does_not_block(monkeypatch):
    from src.domains.runtime.vcs import platform_card as pc

    def _boom(_provider):
        raise RuntimeError("card source down")

    monkeypatch.setattr(pc, "get_platform_card", _boom)
    assert pc.platform_gates_workflow_write("github") is False, "取卡故障按不门禁处理，不误报阻断"


def test_probe_support_is_card_driven_and_registry_bounded():
    from src.domains.mgmt.user import repo_manager as rm

    assert rm.workflows_probe_supported("github") is True
    assert rm.workflows_probe_supported("gitcode") is False
    assert rm.workflows_probe_supported("zzz-unregistered") is False
    assert rm.workflows_probe_supported("") is False


def test_platform_name_set_is_gone():
    from src.domains.mgmt.user import repo_manager as rm

    assert not hasattr(rm, "_WORKFLOWS_SCOPE_PLATFORMS")




def test_decide_keeps_advisory_when_not_required():
    from src.domains.runtime.engine import branch_guard as bg

    verdict = bg.decide_workflow_scope_push("github", [".github/workflows/ci.yml"], None, None)
    assert verdict["allowed"] is True
    assert verdict["reason"] == "workflow_scope_unknown"
    assert "error_code" not in verdict


def test_decide_fails_closed_when_required_and_unknown():
    from src.domains.runtime.engine import branch_guard as bg

    verdict = bg.decide_workflow_scope_push(
        "github", [".github/workflows/ci.yml"], None, None, required=True)
    assert verdict["allowed"] is False
    assert verdict["reason"] == "workflow_scope_required"
    assert verdict["error_code"] == "WORKFLOW_SCOPE_REQUIRED"
    assert verdict["workflow_files"] == [".github/workflows/ci.yml"]
    assert "workflow" in verdict["message"]


def test_decide_still_blocks_explicit_false_with_error_code():
    from src.domains.runtime.engine import branch_guard as bg

    verdict = bg.decide_workflow_scope_push(
        "github", [".github/workflows/ci.yml"], False, {"repo"})
    assert verdict["allowed"] is False
    assert verdict["reason"] == "workflow_scope_missing"
    assert verdict["error_code"] == "WORKFLOW_SCOPE_REQUIRED"


def test_decide_allows_when_required_and_capable():
    from src.domains.runtime.engine import branch_guard as bg

    verdict = bg.decide_workflow_scope_push(
        "github", [".github/workflows/ci.yml"], True, None, required=True)
    assert verdict == {"allowed": True, "reason": "ok", "message": ""}


def test_decide_skips_ungated_platform():
    from src.domains.runtime.engine import branch_guard as bg

    verdict = bg.decide_workflow_scope_push(
        "gitcode", [".github/workflows/ci.yml"], None, None, required=True)
    assert verdict["allowed"] is True and verdict["reason"] == "ok", \
        "gitcode 卡无 workflow 门禁 → 声明必需也不阻断（不误报）"


def test_check_precheck_skips_ungated_platform_before_diff(monkeypatch):
    from src.domains.runtime.engine import branch_guard as bg

    def _fail(*a, **k):
        raise AssertionError("不门禁平台不应做 git diff / scope 探测")

    monkeypatch.setattr(bg, "_workflow_files_changed", _fail)
    verdict = bg.check_workflow_scope_push("gitcode:o/r", "/w", "abc")
    assert verdict["allowed"] is True


def test_check_precheck_uses_requirement_switch(monkeypatch):
    from src.domains.runtime.engine import branch_guard as bg
    import src.domains.mgmt.public as mgmt_public

    monkeypatch.setattr(bg, "_workflow_files_changed",
                        lambda *a, **k: [".github/workflows/ci.yml"])
    monkeypatch.setattr(mgmt_public, "repo_requires_workflow_write", lambda rk: True)
    monkeypatch.setattr(mgmt_public, "credential_workflows_write", lambda uid, p: None)
    monkeypatch.setattr(mgmt_public, "get_host_user_id", lambda rk: "u1")
    monkeypatch.setattr(mgmt_public, "workflow_probe_token", lambda rk: "")
    verdict = bg.check_workflow_scope_push("github:o/r", "/w", "abc")
    assert verdict["allowed"] is False
    assert verdict["error_code"] == "WORKFLOW_SCOPE_REQUIRED"
    assert verdict.get("requirement") == "repo_switch"


def _wire_hook_for_workflow_block(monkeypatch, verdict):
    from src.domains.runtime.engine import branch_guard as bg

    monkeypatch.setattr(bg, "_missing_hook_deps", lambda: [])
    monkeypatch.setattr(bg, "_hook_repo_dir", lambda: "/tmp/wt")
    monkeypatch.setattr(bg, "_initial_expected", lambda *a, **k: None)
    monkeypatch.setattr(bg, "acquire_branch_lease", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(bg, "release_branch_lease", lambda *a, **k: None)
    monkeypatch.setattr(bg, "check_workflow_scope_push", lambda *a, **k: dict(verdict))
    monkeypatch.setattr(bg.sys, "stdin", io.StringIO(
        "refs/heads/main abc123 refs/heads/main def456\n"))


def test_workflow_block_surfaces_stable_error_code_on_stderr(monkeypatch, capsys):
    from src.domains.runtime.engine import branch_guard as bg

    _wire_hook_for_workflow_block(monkeypatch, {
        "allowed": False,
        "reason": "workflow_scope_required",
        "error_code": "WORKFLOW_SCOPE_REQUIRED",
        "message": "补齐 workflow 写权限后重新绑定，不要重复重试同一推送",
    })
    assert bg._hook_main(["github:o/r"]) == 1
    err = capsys.readouterr().err
    assert "WORKFLOW_SCOPE_REQUIRED" in err, \
        f"stderr 必须透出稳定 error_code（实际: {err!r}）"
    assert ERR_VERIFICATION_FAILED not in err


def test_workflow_block_falls_back_to_verification_failed(monkeypatch, capsys):
    from src.domains.runtime.engine import branch_guard as bg

    _wire_hook_for_workflow_block(monkeypatch, {
        "allowed": False,
        "reason": "workflow_scope_missing",
        "message": "workflow scope missing",
    })
    assert bg._hook_main(["github:o/r"]) == 1
    err = capsys.readouterr().err
    assert ERR_VERIFICATION_FAILED in err
    assert "WORKFLOW_SCOPE_REQUIRED" not in err




@pytest.fixture(autouse=True)
def _clean_rc():
    yield
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_repo_credentials WHERE repo_key LIKE ?", (f"%:{NS}/%",))
        c.execute("DELETE FROM user_credentials WHERE CAST(user_id AS TEXT) LIKE ?", (f"{NS}%",))
        db.commit()


def test_requirement_switch_defaults_false_and_round_trips():
    from src.domains.mgmt.user import repo_manager as rm
    from src.domains.insight.public import repo_credential_value

    rk = _rk()
    assert rm.repo_requires_workflow_write(rk) is False, "默认关闭（最小权限）"

    assert rm.set_repo_requires_workflow_write(rk, True) is True
    assert rm.repo_requires_workflow_write(rk) is True
    assert repo_credential_value(rk, "requires_workflow_write") == "true"

    assert rm.set_repo_requires_workflow_write(rk, False) is True
    assert rm.repo_requires_workflow_write(rk) is False, "关闭=删行，等价默认"
    assert repo_credential_value(rk, "requires_workflow_write") == ""

    assert rm.repo_requires_workflow_write("") is False


def test_requirement_switch_read_failure_defaults_false(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    import src.domains.insight.public as insight_public

    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(insight_public, "repo_credential_value", _boom)
    assert rm.repo_requires_workflow_write(_rk()) is False


def test_bot_token_body_distinguishes_absent_from_explicit_empty():
    from src.domains.mgmt.routes import repos as r

    assert r.BotTokenBody(full_name="o/r").bot_token is None
    assert r.BotTokenBody(full_name="o/r", bot_token="").bot_token == ""


def _wire_bot_token_route(monkeypatch, *, switch_result=True):
    from src.domains.mgmt.routes import repos as r
    import src.domains.mgmt.auth.audit as audit
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.user.repo_manager as rm

    calls = {"set": [], "cleared": False}

    def _set(repo_key, required):
        calls["set"].append((repo_key, required))
        return switch_result

    monkeypatch.setattr(r, "_require_repo_bot_token_owner",
                        lambda user, repo_key, verb="配置": None)
    monkeypatch.setattr(udb, "resolve_managed_repo_key", lambda owner, repo: "github:o/r")
    monkeypatch.setattr(rm, "set_repo_requires_workflow_write", _set)
    monkeypatch.setattr(audit, "log_audit", lambda *a, **k: None)
    return calls


def test_switch_only_write_does_not_touch_bot_token(monkeypatch):
    from src.domains.mgmt.routes import repos as r

    calls = _wire_bot_token_route(monkeypatch)
    body = r.BotTokenBody(full_name="o/r", requires_workflow_write=True)
    got = r.set_repo_bot_token(body, user={"id": "u1", "role": "admin"})
    assert calls["set"] == [("github:o/r", True)]
    assert got["requires_workflow_write"] is True
    assert "Bot Token 未改动" in got["message"], \
        "只切开关不应回报「Bot Token 已清除」，更不得清空 bot 凭据"


def test_bind_path_switch_failure_is_explicit(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes import repos as r

    _wire_bot_token_route(monkeypatch, switch_result=False)
    body = r.BotTokenBody(full_name="o/r", bot_token="tok-new",
                          requires_workflow_write=True)
    with pytest.raises(HTTPException) as exc:
        r.set_repo_bot_token(body, user={"id": "u1", "role": "admin"})
    assert exc.value.status_code == 500
    assert exc.value.detail["error_code"] == "WORKFLOW_REQUIREMENT_PERSIST_FAILED"
    assert "未被改动" in exc.value.detail["message"]


def _wire_bind_happy_path(monkeypatch):
    from src.domains.mgmt.routes import repos as r
    import src.domains.mgmt.auth.audit as audit
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.mgmt.vcs as mgmt_vcs
    import src.kernel.session_manager as session_manager

    class _Cursor:
        def __init__(self):
            self.sql = ""

        def execute(self, sql, params=()):
            self.sql = sql

        def fetchone(self):
            if "SELECT 1 FROM managed_repos" in self.sql:
                return (1,)
            if "SELECT bot_username" in self.sql:
                return ("",)
            return None

        @property
        def rowcount(self):
            return 1

    class _DB:
        def cursor(self):
            return _Cursor()

        def commit(self):
            pass

    class _Lock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Provider:
        def verify_token_with_headers(self, token):
            return {"login": "botlogin"}, {"x-oauth-scopes": "repo,workflow"}

        def add_collaborator(self, *a, **k):
            pass

    monkeypatch.setattr(session_manager, "db", _DB())
    monkeypatch.setattr(session_manager, "db_lock", _Lock())
    monkeypatch.setattr(r, "_require_repo_bot_token_owner", lambda *a, **k: None)
    monkeypatch.setattr(udb, "resolve_managed_repo_key", lambda owner, repo: "github:o/r")
    monkeypatch.setattr(udb, "get_host_user_id", lambda repo_key: 0)
    monkeypatch.setattr(r, "get_user_token_for", lambda *a, **k: "invite-token")
    monkeypatch.setattr(rm, "invite_permission_for", lambda *_a, **_k: "push")
    monkeypatch.setattr(
        rm, "get_github_repo_owner_type_status",
        lambda *_a, **_k: {"ok": True, "owner_type": "User", "status": 200, "error": ""})
    monkeypatch.setattr(rm, "workflows_probe_supported", lambda provider: False)
    monkeypatch.setattr(rm, "set_repo_requires_workflow_write", lambda rk, req: True)
    monkeypatch.setattr(audit, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key", lambda rk: _Provider())
    monkeypatch.setattr(r, "update_managed_repo_bot_token", lambda rk, tok: {"ok": True})
    monkeypatch.setattr(r, "update_managed_repo_bot_username", lambda rk, name: None)


def test_bind_path_echoes_switch_state(monkeypatch):
    from src.domains.mgmt.routes import repos as r

    _wire_bind_happy_path(monkeypatch)
    body = r.BotTokenBody(full_name="o/r", bot_token="tok-new",
                          requires_workflow_write=True)
    got = r.set_repo_bot_token(body, user={"id": "u1", "role": "admin",
                                           "username": "someone"})
    assert got["message"] == "Bot Token 已更新"
    assert got["requires_workflow_write"] is True


def test_bind_path_without_switch_keeps_legacy_response_shape(monkeypatch):
    from src.domains.mgmt.routes import repos as r

    _wire_bind_happy_path(monkeypatch)
    body = r.BotTokenBody(full_name="o/r", bot_token="tok-new")
    got = r.set_repo_bot_token(body, user={"id": "u1", "role": "admin",
                                           "username": "someone"})
    assert "requires_workflow_write" not in got


def test_bind_path_github_personal_invites_admin(monkeypatch):
    from src.domains.mgmt.routes import repos as r
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.mgmt.vcs as mgmt_vcs

    _wire_bind_happy_path(monkeypatch)
    seen = {"perm_args": [], "adds": []}

    class _Provider:
        def verify_token_with_headers(self, token):
            return {"login": "botlogin"}, {"x-oauth-scopes": "repo,workflow"}

        def add_collaborator(self, *a, **k):
            seen["adds"].append((a, k))
            return True, ""

    monkeypatch.setattr(mgmt_vcs, "create_provider_from_repo_key",
                        lambda rk: _Provider())
    monkeypatch.setattr(rm, "invite_permission_for",
                        lambda provider, owner_type="": seen["perm_args"].append(
                            (provider, owner_type)) or "admin")

    body = r.BotTokenBody(full_name="o/r", bot_token="tok-new")
    got = r.set_repo_bot_token(body, user={"id": "u1", "role": "admin",
                                           "username": "someone"})
    assert got["message"] == "Bot Token 已更新"
    assert seen["perm_args"] == [("github", "User")], seen
    assert seen["adds"] and seen["adds"][0][0][4] == "admin", seen["adds"]


def test_bind_path_github_owner_type_unavailable_returns_retryable_409(monkeypatch):
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as r
    import src.domains.mgmt.user.repo_manager as rm

    _wire_bind_happy_path(monkeypatch)
    monkeypatch.setattr(
        rm, "get_github_repo_owner_type_status",
        lambda *_a, **_k: {"ok": False, "owner_type": "", "status": 503,
                           "error": "owner_type_probe_failed:UpstreamAPIError"})
    body = r.BotTokenBody(full_name="o/r", bot_token="tok-new")
    with pytest.raises(HTTPException) as ei:
        r.set_repo_bot_token(body, user={"id": "u1", "role": "admin",
                                         "username": "someone"})
    det = ei.value.detail
    assert ei.value.status_code == 409
    assert det["reason"] == "owner_type_unavailable"
    assert det["retryable"] is True
    assert det["upstream_status"] == 503


def test_switch_only_write_failure_does_not_clear_bot_token(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes import repos as r

    _wire_bot_token_route(monkeypatch, switch_result=False)
    body = r.BotTokenBody(full_name="o/r", requires_workflow_write=False)
    with pytest.raises(HTTPException) as exc:
        r.set_repo_bot_token(body, user={"id": "u1", "role": "admin"})
    assert exc.value.status_code == 500
    assert exc.value.detail["error_code"] == "WORKFLOW_REQUIREMENT_PERSIST_FAILED"
    assert "未被改动" in exc.value.detail["message"]




class _FakeHeaders(dict):

    def __init__(self, headers=None):
        super().__init__()
        for k, v in (headers or {}).items():
            self[str(k).lower()] = v


class _FakeRequest:
    def __init__(self, headers=None):
        self.headers = _FakeHeaders(headers)


def test_required_resolution_prefers_repo_switch_then_task_header(monkeypatch):
    from src.domains.mgmt.routes import repos as r

    rk = _rk()
    assert r._workflow_write_required(rk, _FakeRequest()) == ""

    assert r._workflow_write_required(rk, _FakeRequest(
        {"x-grape-requires-workflow-write": "1"})) == "task_header"
    assert r._workflow_write_required(rk, _FakeRequest(
        {"X-Grape-Requires-Workflow-Write": "true"})) == "task_header"
    assert r._workflow_write_required(rk, _FakeRequest(
        {"x-grape-requires-workflow-write": "0"})) == ""

    from src.domains.mgmt.user import repo_manager as rm
    rm.set_repo_requires_workflow_write(rk, True)
    assert r._workflow_write_required(rk, _FakeRequest()) == "repo_switch"
    assert r._workflow_write_required(rk, _FakeRequest(
        {"x-grape-requires-workflow-write": "1"})) == "repo_switch", "仓库开关优先"


def test_exchange_fields_carry_three_state_and_requirement():
    from src.domains.mgmt.routes import repos as r

    fields = r._workflow_exchange_fields(
        {"capability": False, "source": "repo_bot", "capability_key": "workflows_write"},
        "repo_switch")
    assert fields == {
        "workflow_write": False,
        "workflow_write_source": "repo_bot",
        "workflow_write_required": True,
        "workflow_capability_key": "workflows_write",
    }

    unknown = r._workflow_exchange_fields({"capability": None, "source": "git_proxy"}, "")
    assert unknown["workflow_write"] is None
    assert unknown["workflow_write_required"] is False
    assert unknown["workflow_capability_key"] == "workflows_write"


def test_capability_for_credential_bot_levels(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    rk = _rk()
    monkeypatch.setattr(rm, "_repo_bot_workflows_write", lambda repo_key: True)
    got = rm.workflows_capability_for_credential(rk, "github", "bot")
    assert got["capability"] is True and got["capability_key"] == "workflows_write"

    monkeypatch.setattr(rm, "_repo_bot_workflows_write", lambda repo_key: None)
    monkeypatch.setattr(rm, "_global_bot_workflows_write", lambda provider: False)
    got = rm.workflows_capability_for_credential(rk, "github", "bot")
    assert got["capability"] is False, "仓级未声明时回落平台级 bot 能力位"


def test_capability_for_credential_user_levels(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    rk = _rk()
    monkeypatch.setattr(rm, "credential_workflows_write", lambda uid, p: True)
    monkeypatch.setattr("src.kernel.ports.tokens.get_host_user_id", lambda repo_key: "u6174")
    for source in ("pat", "owner_user", "session_user", "user"):
        got = rm.workflows_capability_for_credential(rk, "github", source)
        assert got["capability"] is True, f"{source} 档必须读用户凭据能力位（不得落入未知）"
        assert got["source"] == "pat", "用户档统一读用户凭据级能力位"


def test_capability_for_credential_criteria_channel_is_unknown(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    got = rm.workflows_capability_for_credential(_rk(), "github", "criteria_user")
    assert got["capability"] is None, "受控判据仓通道无已落库能力位 → 未知（不猜）"




def _wire_credential_route(monkeypatch, *, capability, capability_source="bot",
                           required=True):
    from src.domains.mgmt.routes import repos as r
    from src.domains.mgmt import repo_bot_status as rbs
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.runtime.public as runtime_public

    monkeypatch.setattr(r, "repo_has_bot_credential", lambda repo_key: True)
    monkeypatch.setattr(
        r, "_repo_platform_token",
        lambda owner, repo, user, provider="gitcode", with_source=False:
        ("tok-upstream", "bot") if with_source else "tok-upstream")
    monkeypatch.setattr(rbs, "is_invalid", lambda repo_key: False)
    monkeypatch.setattr(rbs, "probe_bot_token", lambda provider, token, repo_key: rbs.STATUS_OK)
    monkeypatch.setattr(
        runtime_public, "clone_params",
        lambda repo_key, token: {"username": "botlogin",
                                 "username_source": "card_bot_username",
                                 "clone_url": "https://example.invalid/o/r.git"})
    monkeypatch.setattr(rm, "repo_requires_workflow_write", lambda repo_key: required)
    monkeypatch.setattr(
        rm, "workflows_capability_for_credential",
        lambda repo_key, provider, source, user_id="": {"capability": capability,
                                                       "source": capability_source,
                                                       "capability_key": "workflows_write"})


def _session_user():
    return {"auth_type": "session_token", "agent_type": "coding", "id": "u6174",
            "username": "someone", "repo_key": "", "session_key": ""}


def _wire_real_platform_token(monkeypatch, *, token="tok-user", host_user_id="u6174"):
    import src.api.deps as deps
    import src.domains.mgmt.user.db as udb
    import src.domains.mgmt.user.repo_manager as rm
    import src.kernel.token_resolver as tr

    monkeypatch.setattr(rm, "repo_token_getters", lambda provider: {})
    monkeypatch.setattr(udb, "get_repo_credential_meta", lambda repo_key, cred_type: None)
    monkeypatch.setattr(udb, "get_host_user_id", lambda repo_key: host_user_id)
    monkeypatch.setattr(udb, "get_host_vcs_username", lambda repo_key: "owner")
    monkeypatch.setattr(
        deps, "get_user_token_for",
        lambda username, user_id="", provider="gitcode": token)

    class _EmptyBotResolver:
        def __init__(self, provider, *, bypass_path_b=False):
            pass

        def resolve_exec_token(self, repo_key):
            from src.kernel.token_resolver import TokenResult

            return TokenResult(token="", level="", repo_key=repo_key)

        def get_token(self, repo_key):
            return ""

    monkeypatch.setattr(tr, "TokenResolver", _EmptyBotResolver)
    import src.domains.mgmt.vcs as mgmt_vcs
    monkeypatch.setattr(mgmt_vcs, "create_provider", lambda provider: object())


def test_real_platform_token_owner_source_drives_capability(monkeypatch):
    from src.domains.mgmt.routes import repos as r
    from src.domains.mgmt.user import repo_manager as rm

    _wire_real_platform_token(monkeypatch)
    user = dict(_session_user(), repo_key="github:o/r")
    token, source = r._repo_platform_token("o", "r", user, "github", with_source=True)
    assert token == "tok-user"
    assert source == "owner_user", "归属者档必须透传选择器细档位（不得压成粗档 user）"

    monkeypatch.setattr(rm, "credential_workflows_write", lambda uid, p: True)
    monkeypatch.setattr("src.kernel.ports.tokens.get_host_user_id", lambda repo_key: "u6174")
    got = rm.workflows_capability_for_credential("github:o/r", "github", source)
    assert got["capability"] is True, "归属者档必须读到已落库能力位，不得判未知"


def test_real_platform_token_session_user_reads_session_capability(monkeypatch):
    from src.domains.mgmt.routes import repos as r
    from src.domains.mgmt.user import repo_manager as rm

    _wire_real_platform_token(monkeypatch, host_user_id="")
    user = dict(_session_user(), id="u-session", repo_key="github:o/r")
    token, source = r._repo_platform_token("o", "r", user, "github", with_source=True)
    assert token == "tok-user"
    assert source == "session_user", "会话用户档必须透传 session_user（不得压成 user）"

    seen = {}

    def _cap(uid, p):
        seen["uid"] = uid
        return uid == "u-session"

    monkeypatch.setattr(rm, "credential_workflows_write", _cap)
    monkeypatch.setattr("src.kernel.ports.tokens.get_host_user_id", lambda repo_key: "u-host")
    got = rm.workflows_capability_for_credential("github:o/r", "github", source,
                                                 user_id="u-session")
    assert got["capability"] is True
    assert seen["uid"] == "u-session", "会话用户档不得读归属者（u-host）的能力位"


def test_git_credential_blocks_with_424_when_required_and_not_capable(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes import repos as r

    _wire_credential_route(monkeypatch, capability=False)
    with pytest.raises(HTTPException) as exc:
        r.get_repo_git_credential("o", "r", request=None, user=_session_user(), p="github")
    assert exc.value.status_code == 424
    detail = exc.value.detail
    assert detail["error_code"] == "WORKFLOW_SCOPE_REQUIRED"
    assert detail["capability"] == "workflows_write"
    assert detail["requirement"] == "repo_switch"
    assert detail["do_not_retry"] is True


def test_git_credential_blocks_when_unknown_and_required(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes import repos as r

    _wire_credential_route(monkeypatch, capability=None, capability_source="unknown")
    with pytest.raises(HTTPException) as exc:
        r.get_repo_git_credential("o", "r", request=None, user=_session_user(), p="github")
    assert exc.value.status_code == 424
    assert exc.value.detail["error_code"] == "WORKFLOW_SCOPE_REQUIRED"


def test_git_credential_returns_capability_without_requirement(monkeypatch):
    from src.domains.mgmt.routes import repos as r

    _wire_credential_route(monkeypatch, capability=False, required=False)
    got = r.get_repo_git_credential("o", "r", request=None, user=_session_user(), p="github")
    assert got["password"] == "tok-upstream"
    assert got["workflow_write"] is False
    assert got["workflow_write_source"] == "bot"
    assert got["workflow_write_required"] is False
    assert got["workflow_capability_key"] == "workflows_write"


def test_git_credential_task_header_declares_requirement(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes import repos as r

    _wire_credential_route(monkeypatch, capability=False, required=False)
    req = _FakeRequest({"X-Grape-Requires-Workflow-Write": "1"})
    with pytest.raises(HTTPException) as exc:
        r.get_repo_git_credential("o", "r", request=req, user=_session_user(), p="github")
    assert exc.value.detail["requirement"] == "task_header"


def test_git_credential_user_source_reads_capability_end_to_end(monkeypatch):
    from src.domains.mgmt.routes import repos as r
    from src.domains.mgmt import repo_bot_status as rbs
    import src.domains.mgmt.user.repo_manager as rm
    import src.domains.runtime.public as runtime_public

    _wire_real_platform_token(monkeypatch, host_user_id="")
    monkeypatch.setattr(r, "repo_has_bot_credential", lambda repo_key: False)
    monkeypatch.setattr(rbs, "public_status", lambda repo_key, has_bot: "")
    monkeypatch.setattr(
        runtime_public, "clone_params",
        lambda repo_key, token: {"username": "userlogin",
                                 "username_source": "card_bot_username",
                                 "clone_url": "https://example.invalid/o/r.git"})
    monkeypatch.setattr(rm, "repo_requires_workflow_write", lambda repo_key: True)
    seen = {}

    def _cap(uid, p):
        seen["uid"] = uid
        return uid == "u-session"

    monkeypatch.setattr(rm, "credential_workflows_write", _cap)
    monkeypatch.setattr("src.kernel.ports.tokens.get_host_user_id", lambda repo_key: "u-host")

    user = dict(_session_user(), id="u-session", repo_key="github:o/r")
    got = r.get_repo_git_credential("o", "r", request=None, user=user, p="github")
    assert got["password"] == "tok-user"
    assert got["workflow_write"] is True, "user 档能力 True 必须回执 true（不得恒 null）"
    assert got["workflow_write_source"] == "pat"
    assert got["workflow_write_required"] is True
    assert seen["uid"] == "u-session", "端点必须按会话用户 id 读能力位（不得读归属者）"


def test_non_gated_platform_keeps_legacy_response_shape(monkeypatch):
    from src.domains.mgmt.routes import repos as r
    import src.domains.mgmt.user.repo_manager as rm

    _wire_credential_route(monkeypatch, capability=False, required=True)

    def _must_not_read(*a, **k):
        raise AssertionError("未门禁平台不应读仓库开关或能力位")

    monkeypatch.setattr(rm, "repo_requires_workflow_write", _must_not_read)
    monkeypatch.setattr(rm, "workflows_capability_for_credential", _must_not_read)
    got = r.get_repo_git_credential("o", "r", request=_FakeRequest(
        {"x-grape-requires-workflow-write": "1"}), user=_session_user(), p="gitcode")
    assert got["password"] == "tok-upstream"
    for key in ("workflow_write", "workflow_write_source", "workflow_write_required",
                "workflow_capability_key"):
        assert key not in got, f"未门禁平台不应出现 {key}（零回归）"




def test_pat_only_never_consults_login_channel(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    def _boom(*a, **k):
        raise AssertionError("PAT-only 不应回落到登录渠道 scope 探测")

    monkeypatch.setattr(rm, "_login_channel_scope", _boom)
    monkeypatch.setattr(rm, "credential_workflows_write", lambda uid, p: False)
    monkeypatch.setattr("src.kernel.ports.tokens.get_host_user_id", lambda repo_key: "u6174")
    got = rm.workflows_capability_for_credential(_rk(), "github", "session_user")
    assert got["capability"] is False and got["source"] == "pat"


def test_unregistered_provider_and_probe_are_explicitly_unknown():
    from src.domains.mgmt.user import repo_manager as rm

    assert rm.workflows_probe_supported("zzz-unregistered") is False
    assert rm.probe_workflow_token_scopes("zzz-unregistered", "tok") is None
    assert rm.probe_workflow_token_scopes("github", "") is None, "空 token 不发请求"


def test_probe_registry_dispatches_without_platform_branch(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    monkeypatch.setattr(rm, "get_github_token_scopes", lambda tok: {"repo", "workflow"})
    assert rm.probe_workflow_token_scopes("github", "tok") == {"repo", "workflow"}
    assert rm.probe_workflow_token_scopes("gitcode", "tok") is None, "未登记探测器 → 未知"


def test_probe_failure_is_unknown(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    def _boom(tok):
        raise RuntimeError("github down")

    monkeypatch.setattr(rm, "get_github_token_scopes", _boom)
    assert rm.probe_workflow_token_scopes("github", "tok") is None


def test_positive_flow_required_and_capable_passes_end_to_end():
    from src.domains.runtime.engine import branch_guard as bg
    from src.domains.mgmt.routes import repos as r

    verdict = bg.decide_workflow_scope_push(
        "github", [".github/workflows/ci.yml"], True, None, required=True)
    assert verdict["allowed"] is True

    fields = r._workflow_exchange_fields(
        {"capability": True, "source": "pat", "capability_key": "workflows_write"},
        "task_header")
    assert fields["workflow_write"] is True
    assert fields["workflow_write_required"] is True