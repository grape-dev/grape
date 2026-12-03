"""Issue #5302：多平台 webhook 归一化对等（A 档）。

覆盖：
- Gitee issue 动词表 + action=merge；
- GitHub issue_comment + issue.pull_request → note_hook_pr，且 issue_id 不取 PR 号；
- issue_edit 台账/marker 的 description 回退链三形态；
- Gitee record_outbound 平台派生与多任务模式 body patch 端点。
"""
import json
import urllib.parse

import pytest

from src.domains.runtime.vcs.dialects import GitHubDialect
from src.domains.runtime.vcs.event_types import (
    ISSUE_ASSIGNED,
    ISSUE_COMMENT,
    ISSUE_LABELED,
    ISSUE_REOPENED,
    ISSUE_UPDATED,
    PR_COMMENT,
    PR_MERGED,
)
from src.domains.runtime.vcs import adapter


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("assign", ISSUE_ASSIGNED),
        ("unassign", ISSUE_ASSIGNED),
        ("label", ISSUE_LABELED),
        ("unlabel", ISSUE_LABELED),
        ("edit", ISSUE_UPDATED),
        ("reopen", ISSUE_REOPENED),
    ],
)
def test_gitee_issue_verbs_normalize(action, expected):
    payload = {
        "action": action,
        "repository": {"full_name": "oschina/grape"},
        "sender": {"login": "xiaoqiu"},
        "issue": {"number": 5, "title": "T1", "body": "b"},
    }
    evt = GitHubDialect().normalize(payload, "Issue Hook", "gitee")
    assert evt["type"] == expected


def test_gitee_merge_action_normalizes_to_merged():
    payload = {
        "action": "merge",
        "repository": {"full_name": "oschina/grape"},
        "sender": {"login": "xiaoqiu"},
        "pull_request": {"title": "MR1", "base": {"ref": "main"}},
    }
    evt = GitHubDialect().normalize(payload, "Merge Request Hook", "gitee")
    assert evt["type"] == PR_MERGED


def _github_pr_issue_comment():
    return {
        "action": "created",
        "repository": {"full_name": "octo/repo"},
        "sender": {"login": "reviewer"},
        "issue": {
            "number": 42,
            "title": "fix: #7 something",
            "pull_request": {"url": "https://api.github.com/repos/octo/repo/pulls/42"},
        },
        "comment": {"id": 99001, "body": "PTAL"},
    }


def test_github_pr_issue_comment_normalizes_to_note_hook_pr():
    payload = _github_pr_issue_comment()
    evt = GitHubDialect().normalize(payload, "issue_comment", "github")
    assert evt["type"] == PR_COMMENT

    raw = json.dumps(payload).encode()
    real = adapter.normalize_event(raw, "issue_comment", "github")
    assert real["type"] == PR_COMMENT


def test_github_pr_issue_comment_issue_id_is_not_pr_number():
    from src.domains.runtime.pipeline.event_pipeline import (
        _extract_pr_number,
        resolve_issue_id,
    )

    payload = _github_pr_issue_comment()
    assert resolve_issue_id(payload) == ""
    assert resolve_issue_id({**payload, "issue": {"number": 42, "title": "plain"}}) == "#42"
    assert _extract_pr_number(
        {"type": "note_hook_pr"}, payload, "note_hook_pr")[0] == "42"


def test_github_plain_issue_comment_stays_issue_comment():
    payload = {
        "action": "created",
        "repository": {"full_name": "octo/repo"},
        "sender": {"login": "reviewer"},
        "issue": {"number": 7, "title": "plain issue"},
        "comment": {"id": 99002, "body": "hi"},
    }
    assert GitHubDialect().normalize(payload, "issue_comment", "github")["type"] == ISSUE_COMMENT
    real = adapter.normalize_event(json.dumps(payload).encode(), "issue_comment", "github")
    assert real["type"] == ISSUE_COMMENT


def test_issue_edit_description_fallback_chain():
    from src.domains.runtime.pipeline.event_pipeline import _issue_description_text

    marker = "<!-- grape-auto-comment -->\nbody"
    assert _issue_description_text({
        "object_attributes": {"description": marker},
        "issue": {"body": "issue-body"},
        "changes": {"body": {"from": "old"}},
    }) == marker
    assert _issue_description_text({"issue": {"body": marker}}) == marker
    assert _issue_description_text({"changes": {"body": {"from": marker}}}) == marker
    assert _issue_description_text({"changes": {"body": {"to": marker}}}) == marker
    assert _issue_description_text({}) == ""


def test_issue_edit_ledger_provider_derived_from_repo_key(monkeypatch):
    from src.domains.runtime import issues_center as ic

    calls = []
    monkeypatch.setattr(
        "src.kernel.outbound_ledger.record_outbound",
        lambda *a, **k: calls.append((a, k)) or True,
    )
    ic._record_issue_edit("gitee:o/r", "o", "r", 7, "body", fallback_provider="gitcode")
    assert calls
    args, _kwargs = calls[0]
    assert args[0] == "gitee"
    assert args[1] == "gitee:o/r"


def test_gitee_multi_task_body_patch_hits_gitee_endpoint(monkeypatch):
    """Gitee 多任务模式 marker 走卡驱动写路径：form 编码 + repo + title（实弹观测形态）。

    红相（修复前）：直接 ``_gitee.request`` 发 JSON、不带 title → Gitee v5 写接口
    400 "body不能为空"，marker 写不进 Issue 正文。
    """
    from src.domains.runtime import issues_center as ic
    from src.domains.runtime.vcs.api_client import VcsApiClient

    calls = []
    monkeypatch.setattr(
        "src.kernel.outbound_ledger.record_outbound",
        lambda *a, **k: calls.append((a, k)) or True,
    )
    seen = []

    def _fake_do_request(url, method, data=None, headers=None, **kwargs):
        seen.append((url, method, data, headers or {}))
        if method == "GET":
            return {"number": 7, "title": "多任务 Issue"}
        return {"number": 7}

    monkeypatch.setattr(VcsApiClient, "_do_request", staticmethod(_fake_do_request))
    # 回归护栏：不得绕过卡驱动写路径直连 gitee.request（旧实现形态；会真的打上游）
    import src.domains.runtime.vcs.providers.gitee as gitee_provider

    def _must_not_bypass(*args, **kwargs):
        raise AssertionError(f"gitee.request bypassed VcsApiClient: {args[:2]}")

    monkeypatch.setattr(gitee_provider, "request", _must_not_bypass)
    ic._patch_issue_body_by_card(
        "tok", "o", "r", 7, "body\n---\n[multi-task-mode]", repo_key="gitee:o/r")

    patches = [s for s in seen if s[1] == "PATCH"]
    assert patches, f"no PATCH issued: {seen}"
    url, _method, data, headers = patches[0]
    assert url.startswith("https://gitee.com/api/v5/repos/o/issues/7?access_token=")
    assert headers.get("Content-Type") == "application/x-www-form-urlencoded"
    form = {k: v[0] for k, v in urllib.parse.parse_qs(data).items()}
    assert form["body"] == "body\n---\n[multi-task-mode]"
    assert form["repo"] == "r"
    assert form["title"] == "多任务 Issue"


def test_internal_trigger_logs_card_resolution_failure(monkeypatch, caplog):
    """内部同步触发：平台卡解析异常必须留痕（此前 `except Exception: None` 静默回落）。"""
    import logging
    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card

    def _boom(provider):
        raise RuntimeError("card boom")

    monkeypatch.setattr(platform_card, "get_platform_card", _boom)
    with caplog.at_level(logging.WARNING):
        ic._internal_issue_trigger_contract("gitee", "o", "r", 7, "title", "me")
    assert any("no usable platform card" in r.getMessage() for r in caplog.records), \
        [r.getMessage() for r in caplog.records]


def test_internal_trigger_logs_backend_resolution_failure(monkeypatch, caplog):
    """内部同步触发：后端解析异常必须留痕（此前 `except Exception: None` 静默回落）。"""
    import logging
    from src.domains.runtime import issues_center as ic
    from src.domains.runtime.vcs import adapter

    def _boom(provider):
        raise RuntimeError("backend boom")

    monkeypatch.setattr(adapter, "get_backend", _boom)
    # 无卡 → 走 gitee_v5 else 分支（会再解析 backend）
    with caplog.at_level(logging.WARNING):
        ic._internal_issue_trigger_contract("gitee", "o", "r", 7, "title", "me")
    assert any("no backend for" in r.getMessage() for r in caplog.records), \
        [r.getMessage() for r in caplog.records]


def test_real_cards_pick_expected_issue_body_writer():
    """有卡的平台一律走卡驱动写链（含 GitLab），只有无卡/未知平台回落 GitCode 写链。"""
    from functools import partial

    from src.domains.runtime import issues_center as ic

    for provider in ("gitee", "gitcode", "github", "gitlab"):
        writer = ic._issue_body_patch_writer(provider)
        assert isinstance(writer, partial), provider
        assert writer.func is ic._patch_issue_body_by_card, provider
        assert writer.keywords.get("provider") == provider, provider
    assert ic._issue_body_patch_writer("not-a-platform") is ic._patch_issue_body


def test_issue_body_writer_is_card_driven_not_name_driven(monkeypatch):
    """能力位分派（架构守护 PR #2854 M-1）：写链由「有没有卡」决定，与平台名无关。"""
    from functools import partial
    from types import SimpleNamespace

    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card

    for card in (SimpleNamespace(issue_write_form="owner_param", api_auth="query_token"),
                 SimpleNamespace(issue_write_form="repo_path", api_auth="token_header"),
                 SimpleNamespace(issue_write_form="repo_path", api_auth="private_token")):
        monkeypatch.setattr(platform_card, "get_platform_card", lambda p, _c=card: _c)
        writer = ic._issue_body_patch_writer("never-heard-of-it")
        assert isinstance(writer, partial), writer
        assert writer.func is ic._patch_issue_body_by_card, writer

    monkeypatch.setattr(platform_card, "get_platform_card", lambda p: None)
    assert ic._issue_body_patch_writer("never-heard-of-it") is ic._patch_issue_body


def test_multi_task_body_patch_has_no_platform_literal_branch():
    """静态守卫（M-1 / A8）：多任务模式 PATCH 不得再按平台名字面量三分支。"""
    import inspect

    from src.domains.runtime import issues_center as ic

    src = inspect.getsource(ic.create_task_via_issue)
    assert '_provider == "github"' not in src
    assert '_provider == "gitee"' not in src
    assert "_patch_issue_body_marker" in src
    assert "asyncio.to_thread(" in src


def test_vcs_write_success_emits_interface_log(monkeypatch, caplog):
    """C-3（架构守护 C-1）：外部 VCS 写成功也要留接口日志（方法 + 脱敏 URL + 耗时 + 状态码）。"""
    import logging

    from src.domains.runtime.vcs.api_client import VcsApiClient
    import src.kernel.upstream_http as upstream_http

    class _Resp:
        status = 200

        def read(self):
            return b'{"number": 7}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(upstream_http, "open_with_policy", lambda req, timeout=30: _Resp())
    with caplog.at_level(logging.INFO):
        out = VcsApiClient._do_request(
            "https://gitee.com/api/v5/repos/o/issues/7?access_token=secret-token",
            "PATCH", '{"body": "x"}',
            {"Content-Type": "application/x-www-form-urlencoded"})
    assert out == {"number": 7}
    lines = [r.getMessage() for r in caplog.records if "VcsApiClient: PATCH" in r.getMessage()]
    assert lines, [r.getMessage() for r in caplog.records]
    line = lines[0]
    assert "200" in line and "ms)" in line, line
    assert "secret-token" not in line, line


def test_card_patch_error_dict_raises_and_skips_ledger(monkeypatch):
    """上游失败（返回 error dict）不得记 issue_edit 台账，且要抛给调用方既有 WARNING 分支。"""
    from src.domains.runtime import issues_center as ic
    from src.domains.runtime.vcs.api_client import VcsApiClient

    ledger = []
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound",
                        lambda *a, **k: ledger.append(a) or True)
    monkeypatch.setattr(VcsApiClient, "_do_request",
                        staticmethod(lambda *a, **k: {"error": "HTTP 400", "error_code": "http_error"}))

    with pytest.raises(RuntimeError) as exc:
        ic._patch_issue_body_by_card("tok", "o", "r", 7, "body", repo_key="gitee:o/r")
    assert "HTTP 400" in str(exc.value), exc.value
    assert ledger == [], ledger


def test_gitee_body_patch_skips_write_when_title_unavailable(monkeypatch):
    """title 回取失败（error dict）时不得发带空 title 的 PATCH（Gitee 会把 title 清空）。"""
    from src.domains.runtime.vcs.api_client import VcsApiClient

    seen = []

    def _fake_do_request(url, method, data=None, headers=None, **kwargs):
        seen.append((url, method))
        return {"error": "HTTP 401", "status_code": 401}

    monkeypatch.setattr(VcsApiClient, "_do_request", staticmethod(_fake_do_request))
    out = VcsApiClient("gitee", "tok", "o", "r").update_issue_body(7, "body")
    assert out.get("error") == "issue_title_unavailable", out
    assert [s for s in seen if s[1] == "PATCH"] == [], seen


def test_github_body_patch_via_card_sends_json(monkeypatch):
    """GitHub 写链收敛到卡驱动后仍是 JSON + token 头（不再走平台专用副本）。"""
    from src.domains.runtime.vcs.api_client import VcsApiClient

    seen = []

    def _fake_do_request(url, method, data=None, headers=None, **kwargs):
        seen.append((url, method, data, headers or {}))
        return {"number": 7}

    monkeypatch.setattr(VcsApiClient, "_do_request", staticmethod(_fake_do_request))
    VcsApiClient("github", "bot-token", "o", "r").update_issue_body(7, "new body")
    patches = [s for s in seen if s[1] == "PATCH"]
    assert patches, seen
    url, _method, data, headers = patches[0]
    assert url.startswith("https://api.github.com/repos/o/r/issues/7")
    assert headers.get("Authorization") == "token bot-token"
    assert data == {"body": "new body"}


def test_gitlab_body_patch_via_card_uses_description(monkeypatch):
    """GitLab 写链走卡驱动 PUT description（此前会落到 GitCode 的 /repos/{o}/{r} 端点）。"""
    from src.domains.runtime.vcs.api_client import VcsApiClient

    seen = []

    def _fake_do_request(url, method, data=None, headers=None, **kwargs):
        seen.append((url, method, data, headers or {}))
        return {"iid": 7}

    monkeypatch.setattr(VcsApiClient, "_do_request", staticmethod(_fake_do_request))
    VcsApiClient("gitlab", "pt", "grp", "proj").update_issue_body(7, "new body")
    puts = [s for s in seen if s[1] == "PUT"]
    assert puts, seen
    url, _method, data, _headers = puts[0]
    assert "/projects/grp%2Fproj/issues/7" in url, url
    assert data == {"description": "new body"}


def test_writer_raises_for_known_platform_without_card(monkeypatch):
    """已知平台取卡失败（降级/异常）→ 抛错，绝不能回落到 GitCode 主机写链。"""
    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card
    import src.domains.platform.capabilities as caps

    monkeypatch.setattr(platform_card, "get_platform_card", lambda p: None)
    monkeypatch.setattr(caps, "known_providers",
                        lambda: {"gitcode", "gitee", "github", "gitlab"}, raising=False)
    with pytest.raises(RuntimeError) as exc:
        ic._issue_body_patch_writer("gitee")
    assert "known platform" in str(exc.value), exc.value


def test_writer_raises_for_table_registered_platform(monkeypatch):
    """表/契约登记但非内置卡、且卡缓存降级为空 → 仍是已知平台，必须抛错而非回落 GitCode。

    架构守护 PR #2854 M-1：已知平台名单只有平台域 ``known_providers()`` 一套口径
    （含表内平台），不在 runtime 再建第二套。
    """
    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card
    import src.domains.platform.capabilities as caps

    monkeypatch.setattr(platform_card, "get_platform_card", lambda p: None)
    monkeypatch.setattr(caps, "known_providers", lambda: {"acme-vcs"}, raising=False)
    with pytest.raises(RuntimeError) as exc:
        ic._issue_body_patch_writer("acme-vcs")
    assert "known platform" in str(exc.value), exc.value


def test_marker_entry_raises_instead_of_misrouting(monkeypatch):
    """create_task 实际调用的入口（线程内执行）同样不得把已登记平台的 marker 写到 GitCode。"""
    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card
    import src.domains.platform.capabilities as caps

    monkeypatch.setattr(platform_card, "get_platform_card", lambda p: None)
    monkeypatch.setattr(caps, "known_providers", lambda: {"gitee"}, raising=False)
    with pytest.raises(RuntimeError):
        ic._patch_issue_body_marker("tok", "gitee", "o", "r", 7, "body", "gitee:o/r")


def test_writer_raises_when_card_lookup_fails_for_known_platform(monkeypatch):
    """取卡抛异常 + 已知平台 → 同样抛错（不得把别的平台 token 写入 gitcode.com）。"""
    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card
    import src.domains.platform.capabilities as caps

    def _boom(provider):
        raise RuntimeError("card build failed")

    monkeypatch.setattr(platform_card, "get_platform_card", _boom)
    monkeypatch.setattr(caps, "known_providers", lambda: {"gitee"}, raising=False)
    with pytest.raises(RuntimeError) as exc:
        ic._issue_body_patch_writer("gitee")
    assert "card build failed" in str(exc.value), exc.value


def test_writer_falls_back_only_for_unknown_platform(monkeypatch):
    """真正未知平台（无卡 + 不在已知名单）才回落 GitCode 历史写链。"""
    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card
    import src.domains.platform.capabilities as caps

    monkeypatch.setattr(platform_card, "get_platform_card", lambda p: None)
    monkeypatch.setattr(caps, "known_providers", lambda: {"gitee"}, raising=False)
    assert ic._issue_body_patch_writer("mystery-vcs") is ic._patch_issue_body

    def _boom(provider):
        raise RuntimeError("card build failed")

    monkeypatch.setattr(platform_card, "get_platform_card", _boom)
    assert ic._issue_body_patch_writer("mystery-vcs") is ic._patch_issue_body


def test_writer_fails_closed_when_known_list_unavailable(monkeypatch):
    """名单取不到时必须 fail-closed（CS3-08）：无法区分未知平台与取卡失败，回落 GitCode 写链
    等于重开「把别的平台 marker 写到 gitcode.com」的路径。"""
    from src.domains.runtime import issues_center as ic
    import src.domains.runtime.vcs.platform_card as platform_card
    import src.domains.platform.capabilities as caps

    monkeypatch.setattr(platform_card, "get_platform_card", lambda p: None)

    def _boom():
        raise RuntimeError("providers boom")

    monkeypatch.setattr(caps, "known_providers", _boom, raising=False)
    with pytest.raises(RuntimeError) as exc:
        ic._issue_body_patch_writer("mystery-vcs")
    assert "known-platform lookup failed" in str(exc.value), exc.value


def test_build_canonical_logs_card_lookup_failure(monkeypatch, caplog):
    """canonical 取卡异常也要留痕（与 _internal_issue_trigger_contract 同口径）。"""
    import logging

    from src.domains.runtime.vcs import canonical
    import src.domains.runtime.vcs.platform_card as platform_card

    def _boom(provider):
        raise RuntimeError("card boom")

    monkeypatch.setattr(platform_card, "get_platform_card", _boom)
    with caplog.at_level(logging.WARNING):
        canonical.build_canonical("gitee", {"type": "issue_opened", "payload": {}},
                                  raw_action="open")
    assert any("no usable platform card" in r.getMessage() for r in caplog.records), \
        [r.getMessage() for r in caplog.records]
