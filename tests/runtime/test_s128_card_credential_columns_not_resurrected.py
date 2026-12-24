from __future__ import annotations

import json

from src.domains.runtime.vcs import card_contract, platform_card
from src.domains.runtime.vcs.card_projection import (
    SEMANTIC_EMPTY_KEYS,
    row_to_card_raw,
)
from src.domains.runtime.vcs.card_sources import PlatformCardAssembler
from src.domains.runtime.vcs.platform_card import (
    _PLATFORM_CARD_COLUMNS,
    _TABLE_SKIP,
    build_platform_card,
)


class _Src:

    name = "fake"

    def __init__(self, raws, degraded=""):
        self._raws = raws
        self.degraded = degraded

    def raws(self):
        return dict(self._raws)


class _File:
    def __init__(self, raws):
        self._raws = raws

    def available(self):
        return True

    def raws(self):
        return dict(self._raws)


class _FakeResp:
    def __init__(self, body: str, status: int = 200):
        self._body = body
        self.status = status

    def read(self):
        return self._body.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _contract_cards(cards: dict) -> dict:
    payload = json.dumps({"cards": cards})
    client = card_contract.PlatformCardContractClient(
        base_url="http://127.0.0.1:8080", token="rta_fake_test_token", timeout=1.0,
        opener=lambda req, timeout=None: _FakeResp(payload))
    return client.fetch_cards()


def _table_row(provider: str, dialect: str, **over):
    row = {
        "provider": provider, "dialect": dialect,
        "name": provider.title(), "host": f"{provider}.example.com",
        "api_base": f"https://{provider}.example.com/api",
        "webhook_verify": "", "branch_create_form": "", "issue_write_form": "",
        "token_storage_field": "", "webhook_token_field": "",
    }
    row.update(over)
    return row


def _table_card(provider: str, dialect: str, **over) -> dict:
    return row_to_card_raw(_table_row(provider, dialect, **over),
                           _PLATFORM_CARD_COLUMNS, _TABLE_SKIP)



def test_projection_keeps_semantic_empty_credential_columns():
    raw = _table_card("gitee", "github")
    assert set(SEMANTIC_EMPTY_KEYS) <= set(raw), (
        f"凭据列空串被投影丢掉，Builder 会回退派生列名: {sorted(raw)}")
    assert raw["token_storage_field"] == ""
    assert raw["webhook_token_field"] == ""


def test_projection_still_drops_other_empty_columns():
    raw = _table_card("gitee", "github")
    assert "webhook_verify" not in raw
    assert "branch_create_form" not in raw
    assert raw["dialect"] == "github"



def test_contract_keeps_semantic_empty_credential_columns():
    got = _contract_cards({"gitee": {
        "dialect": "github", "host": "gitee.example.com",
        "token_storage_field": "", "webhook_token_field": "",
        "webhook_verify": "", "branch_create_form": "",
    }})
    assert got["gitee"]["token_storage_field"] == ""
    assert got["gitee"]["webhook_token_field"] == ""
    assert "webhook_verify" not in got["gitee"]
    assert "branch_create_form" not in got["gitee"]


def test_contract_card_builds_without_resurrecting_columns():
    got = _contract_cards({"gitee": {
        "dialect": "github", "host": "gitee.example.com",
        "token_storage_field": "", "webhook_token_field": "",
    }})
    card = build_platform_card("gitee", got["gitee"])
    assert card.token_storage_field == ""
    assert card.webhook_token_field == ""


def test_contract_non_empty_column_still_wins():
    got = _contract_cards({"gitlab-corp": {
        "dialect": "gitlab", "host": "gl.example.com",
        "token_storage_field": "bot_gitlab_corp_token",
        "webhook_token_field": "gitlab_corp_webhook_token",
    }})
    card = build_platform_card("gitlab-corp", got["gitlab-corp"])
    assert card.token_storage_field == "bot_gitlab_corp_token"
    assert card.webhook_token_field == "gitlab_corp_webhook_token"



def _assembled(table_raws: dict, file_raws: dict) -> dict:
    a = PlatformCardAssembler(
        meta=_Src({}),
        file_source=_File(file_raws),
        builtin=_Src({}),
        fallback_sources=[_Src(table_raws)],
    )
    return a.assemble_raws()


def test_table_row_does_not_resurrect_gitee_gitlab_columns():
    raws = _assembled(
        table_raws={"gitee": _table_card("gitee", "github"),
                    "gitlab": _table_card("gitlab", "gitlab")},
        file_raws={
            "gitee": {"dialect": "github", "host": "gitee.example.com",
                      "token_storage_field": "", "webhook_token_field": ""},
            "gitlab": {"dialect": "gitlab", "host": "gitlab.example.com",
                       "token_storage_field": "", "webhook_token_field": ""},
        },
    )
    for provider in ("gitee", "gitlab"):
        card = build_platform_card(provider, raws[provider])
        assert card.token_storage_field == "", f"{provider} 退役列被重新派生"
        assert card.webhook_token_field == "", f"{provider} 退役 webhook 列被重新派生"


def test_table_row_keeps_legacy_columns_for_gitcode_github():
    raws = _assembled(
        table_raws={"gitcode": _table_card("gitcode", "github"),
                    "github": _table_card("github", "github")},
        file_raws={
            "gitcode": {"dialect": "github", "host": "gitcode.com"},
            "github": {"dialect": "github", "host": "github.com"},
        },
    )
    gc = build_platform_card("gitcode", raws["gitcode"])
    gh = build_platform_card("github", raws["github"])
    assert gc.token_storage_field == "bot_gitcode_token"
    assert gc.webhook_token_field == "gitcode_webhook_token"
    assert gh.token_storage_field == "bot_github_token"
    assert gh.webhook_token_field == "github_webhook_token"


def test_config_only_platform_without_file_card_keeps_derivation():
    raws = _assembled(
        table_raws={"gitlab-alt": _table_card("gitlab-alt", "gitlab")},
        file_raws={},
    )
    card = build_platform_card("gitlab-alt", raws["gitlab-alt"])
    assert card.token_storage_field == "bot_gitlab-alt_token"
    assert card.webhook_token_field == "gitlab-alt_webhook_token"
