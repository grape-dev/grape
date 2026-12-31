import pytest


def _invite_impl(monkeypatch, *, perms, add_result, accept_pending=False,
                 accept_new=False):
    from src.domains.mgmt.user import repo_manager as rm

    calls = {"accept_pending": [], "add": []}
    perm_iter = iter(perms)

    def _perm(*_a, **_k):
        item = next(perm_iter, perms[-1])
        if isinstance(item, Exception):
            raise item
        return item

    def _add(*_a, **_k):
        calls["add"].append(_a)
        if isinstance(add_result, Exception):
            raise add_result
        return add_result

    def _accept_pending(*_a, **_k):
        calls["accept_pending"].append(_a)
        return accept_pending

    def _accept_new(*_a, **_k):
        return accept_new

    monkeypatch.setattr(rm, "vcs_user_permission", _perm)
    monkeypatch.setattr(rm, "get_collaborator_funcs", lambda _p: (_add, None))
    monkeypatch.setattr(rm, "invite_permission_for", lambda _p: "maintainer")
    monkeypatch.setattr(rm, "accept_invite_for_repo", _accept_pending)
    out = rm._ensure_bot_maintainer_impl(
        "gitcode", "acme", "demo", "BOT", "grape_bot", "OWNER",
        accept_fn=_accept_new if accept_new is not None else None)
    return out, calls


def test_existing_maintainer_returns_ok_without_invite(monkeypatch):
    out, calls = _invite_impl(
        monkeypatch, perms=[{"is_maintainer": True, "access_level": 40}],
        add_result=(True, ""), accept_new=None)
    assert out["ok"] is True
    assert out["bot_status"] == "ok"
    assert calls["add"] == []


@pytest.mark.parametrize("add_result,reason,status,retryable", [
    ((False, "无权限操作，请确认你是仓库管理员（HTTP 403）"),
     "invite_permission_denied", 403, False),
    ((False, "仓库 acme/demo 不存在（HTTP 404）"), "invite_not_found", 404, False),
    ((False, "邀请失败（HTTP 422）"), "invite_invalid", 422, False),
    ((False, "GitCode API 调用过于频繁，请稍后重试（HTTP 429）"),
     "invite_rate_limited", 429, True),
    ((False, "GitCode 服务暂时不可用，请稍后重试（HTTP 503）"),
     "invite_upstream_error", 503, True),
    ((False, "邀请失败"), "invite_failed", 0, False),
])
def test_invite_failures_are_classified_with_upstream_info(
        monkeypatch, add_result, reason, status, retryable):
    out, calls = _invite_impl(
        monkeypatch,
        perms=[{"is_maintainer": False, "access_level": 20}],
        add_result=add_result, accept_pending=False, accept_new=False)
    assert out["ok"] is False
    assert out["reason"] == reason
    assert out["bot_status"] == "invite_failed"
    assert out["upstream_status"] == status
    assert out["retryable"] is retryable
    assert out["detail"]
    assert calls["accept_pending"]


def test_invite_exception_code_is_not_swallowed(monkeypatch):
    out, _ = _invite_impl(
        monkeypatch,
        perms=[{"is_maintainer": False, "access_level": 20}],
        add_result=RuntimeError("GitCode API PUT collaborators failed (429): limited"),
        accept_pending=False, accept_new=False)
    assert out["ok"] is False
    assert out["reason"] == "invite_rate_limited"
    assert out["upstream_status"] == 429
    assert out["retryable"] is True


def test_pending_invite_is_accepted_and_verified(monkeypatch):
    out, calls = _invite_impl(
        monkeypatch,
        perms=[{"is_maintainer": False, "access_level": 20},
               {"is_maintainer": True, "access_level": 40}],
        add_result=(False, "无权限操作（HTTP 403）"),
        accept_pending=True, accept_new=False)
    assert out["ok"] is True
    assert out["bot_status"] == "ok"
    assert out["access_level"] == 40
    assert calls["accept_pending"][0] == ("BOT", "acme", "demo", "gitcode")


def test_probe_failure_is_retryable_error_not_permission_denied(monkeypatch):
    out, calls = _invite_impl(
        monkeypatch,
        perms=[RuntimeError("GitCode API GET permission failed (503): down")],
        add_result=(True, ""), accept_pending=False, accept_new=False)
    assert out["ok"] is False
    assert out["bot_status"] == "error"
    assert out["reason"].startswith("permission_probe_failed:")
    assert out["retryable"] is True
    assert out["upstream_status"] == 503
    assert calls["add"] == []


def test_new_invite_accept_failure_without_maintainer_is_accept_failed(monkeypatch):
    out, _ = _invite_impl(
        monkeypatch,
        perms=[{"is_maintainer": False, "access_level": 20}],
        add_result=(True, ""), accept_pending=False, accept_new=False)
    assert out["ok"] is False
    assert out["bot_status"] == "accept_failed"
    assert out["reason"] == "accept_failed"
    assert out["retryable"] is False


def test_repair_path_b_preserves_fine_reason(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm

    monkeypatch.setattr(rm, "ensure_bot_maintainer", lambda *a, **k: {
        "ok": False, "bot_status": "invite_failed",
        "reason": "invite_permission_denied",
        "retryable": False, "upstream_status": 403,
    })
    row = {"repo_owner": "acme", "repo_name": "demo", "host_user_id": "1"}
    out = rm.repair_path_b_repo_identity(
        "gitcode", row, "BOT", "grape_bot", host_token_getter=lambda _u: "OWNER")
    assert out["ok"] is False
    assert out["reason"] == "invite_permission_denied"
    assert out["upstream_status"] == 403
    assert out["retryable"] is False

    missing = rm.repair_path_b_repo_identity(
        "gitcode", row, "BOT", "grape_bot", host_token_getter=lambda _u: "")
    assert missing == {"ok": False, "reason": "host_token_missing"}


@pytest.mark.parametrize("reason,step,status,retryable,action_key", [
    ("invite_permission_denied", "invite_failed", 403, False,
     "repos.host.reason.invite_permission_denied"),
    ("invite_rate_limited", "invite_failed", 429, True,
     "repos.host.reason.invite_rate_limited"),
    ("invite_upstream_error", "invite_failed", 503, True,
     "repos.host.reason.invite_upstream_error"),
    ("accept_failed", "accept_failed", 0, False,
     "repos.host.reason.accept_failed"),
])
def test_bot_permission_409_detail_is_structured(
        monkeypatch, reason, step, status, retryable, action_key):
    from fastapi import HTTPException
    from src.domains.mgmt.user import repo_manager as rm
    from src.domains.mgmt.routes import repos as routes

    monkeypatch.setattr(rm, "ensure_bot_maintainer", lambda *a, **k: {
        "ok": False, "bot_status": step, "reason": reason,
        "access_level": 0, "retryable": retryable, "upstream_status": status,
    })
    with pytest.raises(HTTPException) as ei:
        routes._ensure_bot_identity_for_hosting(
            "gitcode:acme/demo", "acme", "demo", "BOT", "grape_bot",
            "OWNER", "gitcode")
    detail = ei.value.detail
    assert ei.value.status_code == 409
    assert detail["error_code"] == "bot_permission_required"
    assert detail["host_status"] == "bot_missing"
    assert detail["missing"] == ["bot"]
    assert detail["step"] == step
    assert detail["reason"] == reason
    assert detail["provider"] == "gitcode"
    assert detail["bot_username"] == "grape_bot"
    assert detail["retryable"] is retryable
    assert detail["upstream_status"] == status
    assert detail["suggested_action"] == action_key
    assert detail["suggested_action"].isascii()


def test_suggested_action_drops_legacy_non_key_text():
    from fastapi import HTTPException
    from src.domains.mgmt.routes import repos as routes

    with pytest.raises(HTTPException) as ei:
        routes._raise_bot_permission_required(
            "github:acme/demo", "github", "invite_failed",
            upstream_error={"reason": "invite_invalid",
                            "suggested_action": "请手动把机器人设为 Admin"})
    detail = ei.value.detail
    assert detail["suggested_action"] == "repos.host.reason.invite_invalid"
    assert "请手动" not in detail["suggested_action"]