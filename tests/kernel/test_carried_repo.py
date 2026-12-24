from __future__ import annotations

from src.kernel.carried_repo import (implementation_repo_from_event,
                                     parse_implementation_repo)


def test_dict_payload_parses_repo_target_and_branch():
    out = parse_implementation_repo({"target_repo_key": "gitcode:Acme/app",
                                     "target_branch": "feat/x"})
    assert out == {"repo_key": "gitcode:Acme/app", "target": True,
                   "branch": "feat/x"}


def test_json_string_payload_is_parsed():
    out = parse_implementation_repo('{"target_repo_key": "github:Acme/app"}')
    assert out["repo_key"] == "github:Acme/app"
    assert out["branch"] == ""
    assert out["target"] is True


def test_invalid_json_string_yields_empty():
    assert parse_implementation_repo("{not json") == {}
    assert parse_implementation_repo("") == {}


def test_non_dict_payload_yields_empty():
    assert parse_implementation_repo("[1, 2, 3]") == {}
    assert parse_implementation_repo('"Acme/app"') == {}
    assert parse_implementation_repo(None) == {}
    assert parse_implementation_repo({"target_repo_key": ["Acme/app"]}) == {}


def test_repo_key_without_slash_yields_empty():
    assert parse_implementation_repo({"target_repo_key": "just-a-name"}) == {}
    assert parse_implementation_repo({"target_repo_key": "   "}) == {}


def test_key_priority_and_blank_fallback():
    out = parse_implementation_repo({
        "target_repo_key": "github:Acme/top",
        "target_repository": "github:Acme/middle",
        "implementation_repository": "gitlab:Acme/bottom",
    })
    assert out["repo_key"] == "github:Acme/top"

    out = parse_implementation_repo({
        "target_repo_key": "",
        "target_repository": "github:Acme/middle",
        "implementation_repository": "gitlab:Acme/bottom",
    })
    assert out["repo_key"] == "github:Acme/middle"

    out = parse_implementation_repo({"implementation_repository": "gitlab:Acme/bottom"})
    assert out["repo_key"] == "gitlab:Acme/bottom"


def test_unprefixed_key_gets_provider_prefix():
    out = parse_implementation_repo({"target_repo_key": "Acme/app"})
    assert out["repo_key"].endswith(":Acme/app")


def test_event_prefers_top_level_carried_context():
    evt = {"carried_context": {"target_repo_key": "github:Acme/top"},
           "payload": {"carried_context": {"target_repo_key": "github:Acme/inner"}}}
    assert implementation_repo_from_event(evt)["repo_key"] == "github:Acme/top"


def test_event_falls_back_to_payload_and_ignores_non_dict():
    evt = {"payload": {"carried_context": '{"target_repo_key": "github:Acme/inner"}'}}
    assert implementation_repo_from_event(evt)["repo_key"] == "github:Acme/inner"
    assert implementation_repo_from_event(None) == {}
    assert implementation_repo_from_event({"carried_context": None}) == {}
