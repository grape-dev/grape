import re

import pytest


def _src(path):
    return open(path, encoding="utf-8").read()



def test_s75_issues_routes_no_bare_int_number():
    src = _src("src/domains/runtime/routes/issues.py")
    bare = [m.group(0) for m in re.finditer(r"int\(number\)", src)]
    assert not bare, f"bare int(number) remain: {bare}"



def test_s75_chat_token_provider_derived():
    src = _src("src/domains/runtime/routes/chat.py")
    assert "get_user_token_with_refresh" not in src, "chat.py 仍折叠 gitcode token"
    assert "get_user_token_for_repo" in src, "chat.py 未接 provider 派生"


def test_s75_autopilot_scheduler_repo_token_provider_aware():
    for f in ("src/domains/mgmt/routes/autopilot.py", "src/domains/runtime/engine/scheduler.py"):
        s = _src(f)
        assert "get_gitcode_token" not in s, f"{f} 仍 else 折叠 get_gitcode_token"
    assert "resolve_repo_config_level" in _src("src/domains/runtime/engine/scheduler.py"), \
        "scheduler 未接 provider 感知校验（D101 W5 新接缝）"
    assert "get_repo_token_with_refresh" in _src("src/domains/mgmt/routes/autopilot.py"), \
        "autopilot 未接 provider 感知 token"


def test_s75_repos_remove_flow_token_derived():
    src = _src("src/domains/mgmt/routes/repos.py")
    assert "get_user_token_with_refresh" not in src, "repos.py 仍有 gitcode 折叠 token 点"



def test_s75_no_ident_isdigit_gates():
    offenders = []
    for f, pats in (
        ("src/domains/runtime/pipeline/event_pipeline.py", [r"_issue_num\.isdigit\(\)"]),
        ("src/prompt_builder.py", [r"_issue_num\.isdigit\(\)"]),
        ("src/domains/runtime/engine/service.py", [r"_issue_num\.isdigit\(\)",
                                    r"_issue_id[^ ]*\.isdigit\(\)"]),
        ("src/domains/runtime/im/handler_async.py", [r"_iss\.isdigit\(\)"]),
    ):
        src = _src(f)
        for pat in pats:
            for m in re.finditer(pat, src):
                offenders.append(f"{f}: {m.group(0)}")
    assert not offenders, f"ident isdigit gates remain: {offenders}"



def test_s75_clarify_comment_no_gitcode_hardcode():
    src = _src("src/domains/runtime/routes/issues.py")
    hits = [l for l in src.splitlines()
            if "gitcode.com/api" in l and "comments" in l]
    assert not hits, f"clarify comment 仍硬编码 gitcode URL: {hits[:2]}"


def test_s75_fetch_comments_provider_aware():
    src = _src("src/domains/runtime/engine/service.py")
    hits = [l for l in src.splitlines()
            if "gitcode.com/api" in l and "comments" in l]
    assert not hits, f"_fetch_issue_comments 仍硬编码: {hits[:2]}"



def test_s75_chat_gitee_token_derived():
    from src.api.deps import get_user_token_for_repo
    with _patch_identity({"gitee": "gt-1", "gitcode": ""}):
        tok = get_user_token_for_repo("gitee:acme/web", "u1", user_id=1)
    assert tok == "gt-1"


def _patch_identity(mapping):
    from unittest.mock import patch

    def _fake(username, provider):
        return mapping.get(provider, "")
    return patch("src.api.deps._get_oauth_token_from_identity", side_effect=_fake)
