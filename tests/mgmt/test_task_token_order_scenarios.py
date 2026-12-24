from __future__ import annotations

import pytest

import src.domains.mgmt.user.db as user_db
import src.domains.mgmt.user.task_token_identity as tti
import src.kernel.token_resolver as tr
from src.api import db_setup


@pytest.fixture()
def wiring(monkeypatch):
    state = {"rc": ("", ""), "user": ("", ""), "chain": "chain-token", "calls": []}

    class _Head:
        def __init__(self, provider):
            pass

        def resolve(self, repo_key):
            state["calls"].append("rc")
            return state["rc"]

    monkeypatch.setattr(tr, "ExplicitRepoBotToken", _Head)
    monkeypatch.setattr(tr, "create_provider_from_repo_key", lambda rk: object())
    monkeypatch.setattr(tti, "user_identity_token",
                        lambda task, repo_key: (state["calls"].append("user") or state["user"]))
    monkeypatch.setattr(user_db, "get_github_token", lambda repo_key="": state["chain"])
    monkeypatch.setattr(user_db, "get_repo_token_with_refresh", lambda repo_key: state["chain"])
    return state


RK = "github:yangaiwu/hello-blog"


def test_s1_explicit_repo_bot_wins_over_dispatch_identity(wiring):
    wiring["rc"] = ("rc-bot-token", "")
    wiring["user"] = ("person-token", "account")
    tok = user_db.get_task_token({"repo_key": RK, "user_id": "2"})
    assert tok == "rc-bot-token"
    assert wiring["calls"] == ["rc"], "rc 可用时不得再走派发身份"


def test_s2_unusable_rc_row_falls_to_dispatch_identity(wiring):
    wiring["rc"] = ("", "expired")
    wiring["user"] = ("person-token", "account")
    tok = user_db.get_task_token({"repo_key": RK, "user_id": "2"})
    assert tok == "person-token"
    assert wiring["calls"] == ["rc", "user"]


def test_s3_no_rc_row_uses_dispatch_identity(wiring):
    wiring["rc"] = ("", "")
    wiring["user"] = ("person-token", "account")
    assert user_db.get_task_token({"repo_key": RK, "user_id": "2"}) == "person-token"


def test_s4_no_identity_token_falls_back_to_chain(wiring):
    wiring["rc"] = ("", "expired")
    wiring["user"] = ("", "account")
    assert user_db.get_task_token({"repo_key": RK, "user_id": "2"}) == "chain-token"
    assert wiring["calls"] == ["rc", "user"]


def test_s5_task_row_token_skips_everything(wiring):
    tok = user_db.get_task_token({"repo_key": RK, "repo_gitcode_token": "row-token"})
    assert tok == "row-token"
    assert wiring["calls"] == []


def test_s6_undecryptable_rc_row_also_falls_through(wiring):
    wiring["rc"] = ("", "undecryptable")
    wiring["user"] = ("person-token", "account")
    assert user_db.get_task_token({"repo_key": RK, "user_id": "2"}) == "person-token"


def test_s7_plugin_seed_failure_propagates(monkeypatch):
    monkeypatch.setattr(db_setup, "_fn_create_plugin_tables_b1", lambda: None)

    def _boom():
        raise RuntimeError("seed exploded")

    monkeypatch.setattr(db_setup, "_fn_plugin_category_seed_b1", _boom)
    with pytest.raises(RuntimeError):
        db_setup._fn_plugin_tables_and_seed_b1()
