from __future__ import annotations

import pytest
from fastapi import HTTPException

from issue_3713_fakes import CredWorld, install, restore_ports, snapshot_ports
from src.domains.mgmt.routes.repos import _repo_platform_token
from src.domains.mgmt.user.db import get_task_token, get_repo_bot_token_no_global
from src.domains.runtime.engine import repogit
from src.kernel.token_resolver import ExplicitRepoBotToken, resolve_exec_token

SESSION_USER = {"auth_type": "session_token", "id": "0", "username": "",
                "agent_type": "coding"}
RK = "gitee:acme/demo"
OWNER, REPO = "acme", "demo"
RC_BOT = "rc-bot-token-0123456789abcdef01234567"
OWNER_PAT = "owner-pat-0123456789abcdef01234567"
GLOBAL_BOT = "global-bot-token-should-never-leak"


def _exchange():
    return _repo_platform_token(OWNER, REPO, dict(SESSION_USER), "gitee")


def _worktree_chain():
    return get_task_token({"repo_key": RK})


def _exchange_stage():
    with pytest.raises(HTTPException) as ei:
        _exchange()
    assert ei.value.status_code == 424, ei.value.detail
    return ei.value.detail.get("stage")



@pytest.fixture(autouse=True)
def _ports_baseline():
    snapshot = snapshot_ports()
    yield
    restore_ports(snapshot)

def test_guard1_same_token_both_entries_path_a(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=RC_BOT, global_bot=GLOBAL_BOT))

    assert _exchange() == RC_BOT
    assert _worktree_chain() == RC_BOT, "建树链看不见 rc 行 → 同一份数据两个答案"


def test_guard2_empty_rc_row_is_treated_as_missing_both_entries(monkeypatch):
    install(monkeypatch, CredWorld(rc_value="", global_bot=GLOBAL_BOT))

    assert _exchange() == GLOBAL_BOT
    assert _worktree_chain() == GLOBAL_BOT
    sel = resolve_exec_token(RK)
    assert sel.stage == "" and sel.token == GLOBAL_BOT and sel.level == "global_bot"
    assert repogit.worktree_credential_error(RK) == ""


def test_guard2b_empty_rc_row_on_path_b_uses_global_bot(monkeypatch):
    """空值行 + path-B：有全局 bot 时必须使用全局 bot，不回落 owner PAT。"""
    install(monkeypatch, CredWorld(rc_value="", host_user_id="15962",
                                   user_tokens={"15962": OWNER_PAT},
                                   global_bot=GLOBAL_BOT))
    assert _exchange() == GLOBAL_BOT
    assert _worktree_chain() == GLOBAL_BOT
    assert resolve_exec_token(RK).level == "global_bot"


def test_guard3_path_b_with_rc_uses_rc_bot_both_entries(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=RC_BOT, host_user_id="15962",
                                   user_tokens={"15962": OWNER_PAT},
                                   global_bot=GLOBAL_BOT))

    assert _exchange() == RC_BOT
    assert _worktree_chain() == RC_BOT, (
        "path-B 守卫在 rc 读取之前 → 归属于宿主用户的私仓仍读不到显式 bot 行")
    sel = resolve_exec_token(RK)
    assert sel.token == RC_BOT and sel.level == "rc_bot" and sel.stage == ""


# ── 守卫 4：path-B + 无 rc 行 → 回落归属者，绝不落全局 bot ─────────────────
def test_guard4_path_b_without_rc_uses_global_bot_when_configured(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=None, host_user_id="15962",
                                   user_tokens={"15962": OWNER_PAT},
                                   global_bot=GLOBAL_BOT))

    assert _exchange() == GLOBAL_BOT
    assert _worktree_chain() == GLOBAL_BOT
    sel = resolve_exec_token(RK)
    assert sel.level == "global_bot" and sel.token == GLOBAL_BOT


def test_guard5_expired_rc_row_skips_to_next_level_both_entries(monkeypatch):
    world = CredWorld(rc_value=RC_BOT, bot_status="expired", host_user_id="15962",
                      user_tokens={"15962": OWNER_PAT}, global_bot=GLOBAL_BOT)
    install(monkeypatch, world)

    assert _exchange() == GLOBAL_BOT
    assert _worktree_chain() == GLOBAL_BOT
    sel = resolve_exec_token(RK)
    assert sel.stage == "" and sel.level == "global_bot"
    assert repogit.worktree_credential_error(RK) == ""


def test_guard6_idempotent_both_entries(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=RC_BOT, host_user_id="15962",
                                   user_tokens={"15962": OWNER_PAT},
                                   global_bot=GLOBAL_BOT))

    first = (_exchange(), _worktree_chain(), resolve_exec_token(RK))
    second = (_exchange(), _worktree_chain(), resolve_exec_token(RK))

    assert first[0] == second[0] == RC_BOT
    assert first[1] == second[1] == RC_BOT
    assert (first[2].token, first[2].level) == (second[2].token, second[2].level)


def test_explicit_level_exposes_no_bypass_switch():
    import inspect

    params = inspect.signature(ExplicitRepoBotToken.__init__).parameters
    assert "bypass_path_b" not in params, (
        "ExplicitRepoBotToken 只读 rc 行，不得提供 bypass 参数")
    source = inspect.getsource(ExplicitRepoBotToken)
    assert "bypass_path_b=" not in source and "bypass_path_b =" not in source, (
        "该类不得通过 bypass 落地（会把 global bot 一并解锁）")


def test_identity_face_unchanged_with_explicit_row(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=RC_BOT, host_user_id="15962",
                                   user_tokens={"15962": OWNER_PAT},
                                   global_bot=GLOBAL_BOT))
    from src.kernel.token_resolver import get_bot_identity_token

    assert get_bot_identity_token(RK) == RC_BOT


def test_no_global_face_drops_expired_explicit_value(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=RC_BOT, bot_status="expired",
                                   host_user_id="15962",
                                   user_tokens={"15962": OWNER_PAT},
                                   global_bot=GLOBAL_BOT))

    got = get_repo_bot_token_no_global(RK)
    assert got != RC_BOT, "read_stored_token 不查过期 → 旧值必须在这里被挡住"
    assert got == OWNER_PAT