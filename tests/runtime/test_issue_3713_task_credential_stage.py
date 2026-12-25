from __future__ import annotations

import pytest

import inspect

from issue_3713_fakes import CredWorld, install, restore_ports, snapshot_ports
from src.domains.runtime.engine import agent as agent_mod
from src.domains.runtime.engine import repogit

RK = "gitee:acme/demo"



@pytest.fixture(autouse=True)
def _ports_baseline():
    snapshot = snapshot_ports()
    yield
    restore_ports(snapshot)

def test_expired_rc_row_degrades_instead_of_failing(monkeypatch):
    install(monkeypatch, CredWorld(rc_value="rc-bot-token", bot_status="expired",
                                   host_user_id="15962",
                                   user_tokens={"15962": "owner-pat"}))
    assert repogit.worktree_credential_error(RK) == ""


def test_expired_rc_row_without_fallback_is_reported_not_configured(monkeypatch):
    install(monkeypatch, CredWorld(rc_value="rc-bot-token", bot_status="expired",
                                   host_user_id="15962", user_tokens={}))
    err = repogit.worktree_credential_error(RK)
    assert err.startswith("credential_not_configured"), err


def test_empty_rc_row_is_not_attributed_to_credentials(monkeypatch):
    install(monkeypatch, CredWorld(rc_value="", host_user_id="15962",
                                   user_tokens={"15962": "owner-pat"}))
    assert repogit.worktree_credential_error(RK) == ""


def test_empty_repository_is_reported_as_empty_repo(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=None, host_user_id="15962"))
    monkeypatch.setattr(repogit, "repo_base_has_refs", lambda rk: False)
    err = repogit.worktree_credential_error(RK)
    assert err.startswith("empty_repo"), err
    assert "凭据" in err


def test_nonempty_repository_without_credential_is_still_attributed(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=None, host_user_id="15962"))
    monkeypatch.setattr(repogit, "repo_base_has_refs", lambda rk: True)
    assert repogit.worktree_credential_error(RK).startswith("credential_not_configured")


def test_undecryptable_rc_degrades_to_the_next_level(monkeypatch):
    install(monkeypatch, CredWorld(rc_undecryptable=True, host_user_id="15962"))
    err = repogit.worktree_credential_error(RK)
    assert err.startswith("credential_not_configured"), err
    assert not err.startswith("credential_undecryptable")


def test_no_credential_at_all_reports_not_configured(monkeypatch):
    install(monkeypatch, CredWorld(rc_value=None, host_user_id="15962"))
    assert repogit.worktree_credential_error(RK).startswith("credential_not_configured")


def test_usable_token_is_not_blamed_for_worktree_failure(monkeypatch):
    install(monkeypatch, CredWorld(rc_value="rc-bot-token", host_user_id="15962"))
    assert repogit.worktree_credential_error(RK) == "", (
        "凭据可用 → 建树失败原因在 git 侧，不得凭空归因到凭据")


def test_empty_repo_key_is_silent(monkeypatch):
    install(monkeypatch, CredWorld(rc_value="rc-bot-token"))
    assert repogit.worktree_credential_error("") == ""


def test_credential_block_result_shape(monkeypatch):
    install(monkeypatch, CredWorld(rc_undecryptable=True, host_user_id="15962"))
    blk = agent_mod.credential_block_result("t_1", RK)
    assert blk is not None
    assert blk["_started"] is False
    assert blk["_error"].startswith("credential_not_configured")


def test_credential_block_result_none_when_usable(monkeypatch):
    install(monkeypatch, CredWorld(rc_value="rc-bot-token", host_user_id="15962"))
    assert agent_mod.credential_block_result("t_1", RK) is None


def test_execute_flow_wires_the_credential_block():
    src = inspect.getsource(agent_mod._execute_task_impl)
    assert "ensure_issue_worktree(" in src
    assert "worktree_block_result(" in src, (
        "建树失败后必须按凭据归因阻断，否则又回到「只读降级交付」")
    assert "_started" in src


def test_worktree_block_result_delegates_to_credential_attribution():
    src = inspect.getsource(agent_mod.worktree_block_result)
    assert "credential_block_result(" in src
    assert "worktree_failure_error(" in src
