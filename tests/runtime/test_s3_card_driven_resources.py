from __future__ import annotations

import json

import pytest

import src.domains.runtime.vcs.platform_card as platform_card
from src.domains.runtime.vcs.platform_card import (
    PlatformCardError, build_platform_card,
    invalidate_platform_card_cache,
)

_LEGACY = ("gitcode", "github", "gitee", "gitlab")


def _declarable_rule(rule):
    if isinstance(rule, str):
        return rule
    if isinstance(rule, dict):
        if rule.get("drop"):
            return {"drop": True}
        if "transform" not in rule and "native" in rule:
            out = {"native": rule["native"]}
            if "values" in rule:
                out["values"] = dict(rule["values"])
            return out
    return None


def _rehearsal_resources(mod):
    from src.domains.runtime.vcs.providers import github as gh
    rules = {}
    skipped = set()
    for (res, op), field_rules in mod._RULES.items():
        card_rule = {}
        for field_name, rule in field_rules.items():
            dec = _declarable_rule(rule)
            if dec is None:
                skipped.add((res, op, field_name))
                continue
            card_rule[field_name] = dec
        if card_rule:
            rules[f"{res}.{op}"] = card_rule
    resources = {"repo_segment": "repos/{owner}/{repo}", "rules": rules}
    if getattr(mod, "PATH_MAP", None):
        resources["path_map"] = dict(mod.PATH_MAP)
    qs = {k: v for k, v in mod._QUERY_STATE.items() if gh._QUERY_STATE.get(k) != v}
    if qs:
        resources["query_state"] = qs
    return resources, skipped


@pytest.fixture(scope="module")
def rehearsal_cards(tmp_path_factory):
    from src.domains.runtime.vcs.providers import _MODULES
    d = tmp_path_factory.mktemp("rehearsal_cards")
    skipped_all = {}
    for p in _LEGACY:
        resources, skipped = _rehearsal_resources(_MODULES[p])
        skipped_all[p] = skipped
        base = platform_card.get_platform_card(p)
        assert base is not None
        raw = {"name": base.name, "dialect": base.dialect, "host": base.host,
               "webhook_path": base.webhook_path, "event_header": base.event_header,
               "api_base": base.api_base, "api_auth": base.api_auth,
               "webhook_verify": base.webhook_verify, "clone_auth": base.clone_auth}
        raw["resources"] = resources
        (d / f"{p}.json").write_text(json.dumps(raw), encoding="utf-8")
    return d, skipped_all


@pytest.mark.parametrize("provider", _LEGACY)
def test_dual_track_equivalence(rehearsal_cards, monkeypatch, provider):
    from src.domains.runtime.vcs.providers import _MODULES, translate_inbound, translate_query_state
    d, skipped_all = rehearsal_cards
    monkeypatch.setattr(platform_card, "_CONFIGS_DIR", str(d))
    invalidate_platform_card_cache()
    try:
        card = platform_card.get_platform_card(provider)
        assert card is not None and card.resources
        mod = _MODULES[provider]
        skipped = skipped_all[provider]
        for (res, op), field_rules in mod._RULES.items():
            declarable = {fn for fn in field_rules
                          if (res, op, fn) not in skipped}
            if not declarable:
                continue
            neutral = {fn: f"v_{fn}" for fn in declarable}
            ctx = {"owner_repo": "o/r", "owner": "o", "repo": "r"}
            module_out = mod.translate(res, op, dict(neutral), dict(ctx))
            card_out = translate_inbound(provider, res, op, dict(neutral), dict(ctx))
            assert card_out == module_out, f"{provider} {res}.{op} 双轨输出偏离"
        for state in ("open", "closed", "all"):
            assert translate_query_state(provider, state) == mod.query_state(state)
    finally:
        invalidate_platform_card_cache()


def test_dual_track_transform_fields_stay_module_only(rehearsal_cards):
    _, skipped_all = rehearsal_cards
    assert ("pulls", "create", "related_issue_nums") in skipped_all["github"]
    assert ("issues", "create", "assignee") in skipped_all["github"]
    assert ("pulls", "create", "related_issue_nums") in skipped_all["gitcode"]
    assert ("issues", "create", "assignee") not in skipped_all["gitee"]


def _expect_error(raw, needle_path, needle_fmt):
    with pytest.raises(PlatformCardError) as ei:
        build_platform_card("guardp", raw)
    msg = str(ei.value)
    assert "guardp" in msg, f"报错缺卡 ID: {msg}"
    assert needle_path in msg, f"报错缺字段路径 {needle_path}: {msg}"
    assert needle_fmt in msg, f"报错缺期望格式 {needle_fmt}: {msg}"


def test_guard_resources_optional():
    card = build_platform_card("guardp", {"host": "g.example.com"})
    assert card.resources == {}


def test_guard_repo_segment_placeholder_required():
    _expect_error({"host": "g.example.com",
                   "resources": {"repo_segment": "projects/foo"}},
                  "resources.repo_segment", "{owner}")


def test_guard_repo_segment_static_path_not_flagged():
    card = build_platform_card("guardp", {
        "host": "g.example.com",
        "resources": {"repo_segment": "repos/{owner}/{repo}",
                      "path_map": {"/pulls": "/merge_requests"}}})
    assert card.resources["path_map"] == {"/pulls": "/merge_requests"}


def test_guard_rules_key_shape():
    _expect_error({"host": "g.example.com",
                   "resources": {"rules": {"issuescreate": {"title": "title"}}}},
                  "resources.rules", "<resource>.<op>")


def test_guard_rule_missing_native():
    _expect_error({"host": "g.example.com",
                   "resources": {"rules": {"issues.create": {"state": {"values": {}}}}}},
                  "resources.rules['issues.create']['state']", "native")


def test_guard_unknown_key():
    _expect_error({"host": "g.example.com",
                   "resources": {"paths": {}}},
                  "resources", "未知键")


def test_guard_query_state_keys():
    _expect_error({"host": "g.example.com",
                   "resources": {"query_state": {"opened": "opened"}}},
                  "resources.query_state", "all")


def test_card_only_provider_gate():
    from src.api.git_repo_api import _is_supported_provider
    assert _is_supported_provider("github") is True
    assert _is_supported_provider("nosuchp_xyz") is False



def _tpl_card(provider, rules):
    return build_platform_card(provider, {"host": f"{provider}.example.com", "resources": {"rules": rules}})


def _tpl_rules(field_rule):
    return {"issues.create": dict(field_rule)}


def test_tpl_1_append_closes_number():
    card = _tpl_card("zztpl", _tpl_rules(
        {"body": {"mode": "append", "trigger": "number",
                  "template": "{body}\n\nCloses #{number}"}}))
    rules = card.resources["rules"]["issues.create"]
    from src.domains.runtime.vcs.providers.base import apply_rules
    out = apply_rules(rules, {"body": "修复说明", "number": 12}, {})
    assert out["body"] == "修复说明\n\nCloses #12"


def test_tpl_2_bad_trigger_field_build_red():
    with pytest.raises(PlatformCardError) as ei:
        _tpl_card("zztpl", _tpl_rules(
            {"body": {"mode": "append", "trigger": "numbr",
                      "template": "{body}\n\nCloses #{number}"}}))
    msg = str(ei.value)
    assert "zztpl" in msg and "issues.create" in msg.replace("'", "") and "trigger" in msg


def test_tpl_3_mode_default_replace():
    card = _tpl_card("zztpl", _tpl_rules(
        {"title": {"trigger": "number", "template": "[{number}] {title}"}}))
    rules = card.resources["rules"]["issues.create"]
    from src.domains.runtime.vcs.providers.base import apply_rules
    out = apply_rules(rules, {"title": "标题", "number": 7}, {})
    assert out["title"] == "[7] 标题"


def test_tpl_4_placeholder_typo_build_red():
    with pytest.raises(PlatformCardError) as ei:
        _tpl_card("zztpl", _tpl_rules(
            {"body": {"mode": "append", "template": "{body} {numbr}"}}))
    assert "numbr" in str(ei.value)


def test_tpl_5_cross_field_template_plus_values():
    card = _tpl_card("zztpl", {"issues.create": {
        "body": {"mode": "append", "trigger": "number",
                 "template": "{body}\n\nCloses #{number}"},
        "state": {"native": "state", "values": {"open": "opened"}},
    }})
    rules = card.resources["rules"]["issues.create"]
    from src.domains.runtime.vcs.providers.base import apply_rules
    out = apply_rules(rules, {"body": "b", "number": 3, "state": "open"}, {})
    assert out["body"] == "b\n\nCloses #3" and out["state"] == "opened"


def test_tpl_6_runtime_missing_placeholder_strict_raises():
    card = _tpl_card("zztpl", _tpl_rules(
        {"title": {"trigger": "number", "template": "[{number}] {title}"}}))
    rules = card.resources["rules"]["issues.create"]
    from src.domains.runtime.vcs.providers.base import apply_rules
    with pytest.raises(ValueError) as ei:
        apply_rules(rules, {"number": 12}, {})
    assert "title" in str(ei.value)


def test_tpl_7_trigger_empty_no_output():
    card = _tpl_card("zztpl", _tpl_rules(
        {"title": {"trigger": "number", "template": "[{number}] {title}"}}))
    rules = card.resources["rules"]["issues.create"]
    from src.domains.runtime.vcs.providers.base import apply_rules
    out = apply_rules(rules, {"title": "标题"}, {})
    assert "title" not in out


def test_tpl_8_same_field_template_values_mutually_exclusive():
    with pytest.raises(PlatformCardError) as ei:
        _tpl_card("zztpl", _tpl_rules(
            {"body": {"mode": "append", "template": "{body} x",
                      "values": {"a": "b"}}}))
    assert "互斥" in str(ei.value)
