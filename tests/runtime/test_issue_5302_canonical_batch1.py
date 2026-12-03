"""Issue #5302 批次 1：canonical 出口 / 守卫读 canonical / 对象族 / E7。

覆盖验收断言 1/3/4/7/10/11/13/14/20 的批次 1 子集：
- 四平台同一动作 canonical 字段逐字段相等；
- Gitee 元数据动词与 merge、GitHub PR 讨论评论对象族；
- 守卫按 canonical 读正文/内容键，PR 号不落 issue_id；
- `_raw_action` 在两条家族由同一处写出；
- 内部同步触发按平台卡构造载荷/事件头（source=provider）；
- 平台卡五个声明位校验与四张卡加载自检；
- E7 运行域经域感知引擎读平台行，两个 bot 名单函数均可见。
"""
import json
import threading

import pytest

from src.domains.runtime.vcs import adapter


def _norm(provider, body, header):
    return adapter.normalize_event(json.dumps(body).encode(), header, provider)


_OPEN_CASES = {
    "gitcode": (
        {"action": "open", "object_attributes": {"iid": 7, "title": "T", "action": "open"},
         "repository": {"full_name": "o/r"}, "user": {"username": "u"}},
        "Issue Hook",
    ),
    "github": (
        {"action": "opened", "issue": {"number": 7, "title": "T"},
         "repository": {"full_name": "o/r"}, "sender": {"login": "u"}},
        "issues",
    ),
    "gitlab": (
        {"object_kind": "issue",
         "object_attributes": {"iid": 7, "title": "T", "action": "open"},
         "project": {"path_with_namespace": "o/r"}, "user": {"username": "u"}},
        "Issue Hook",
    ),
    "gitee": (
        {"action": "open", "issue": {"number": 7, "title": "T"},
         "repository": {"full_name": "o/r"}, "sender": {"login": "u"}},
        "Issue Hook",
    ),
}


def test_four_platforms_canonical_fields_equal():
    """断言 7：同一组四平台真实形态载荷 canonical 字段逐字段相等。"""
    results = {}
    for provider, (body, header) in _OPEN_CASES.items():
        evt = _norm(provider, body, header)
        results[provider] = (
            evt["type"], evt["canonical_action"], evt["canonical_object_family"],
        )
    assert len(set(results.values())) == 1, results
    assert results["gitcode"] == ("issue_opened", "open", "issue")


@pytest.mark.parametrize(
    ("action", "header", "expected_type", "expected_action"),
    [
        ("assign", "Issue Hook", "issue_assigned", "update"),
        ("unassign", "Issue Hook", "issue_assigned", "update"),
        ("label", "Issue Hook", "issue_labeled", "update"),
        ("unlabel", "Issue Hook", "issue_labeled", "update"),
        ("edit", "Issue Hook", "issue_updated", "update"),
        ("reopen", "Issue Hook", "issue_reopened", "reopen"),
        ("merge", "Merge Request Hook", "pull_request_merged", "merge"),
    ],
)
def test_gitee_verbs_via_canonical_exit(action, header, expected_type, expected_action):
    """断言 1（批次 1 子集）：Gitee 动词 → canonical 事件/动作。"""
    evt = _norm("gitee", {
        "action": action,
        "issue": {"number": 5, "title": "T"},
        "pull_request": {"title": "MR", "base": {"ref": "main"}},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }, header)
    assert evt["type"] == expected_type
    assert evt["canonical_action"] == expected_action


def test_github_pr_comment_object_family_and_content_key():
    """断言 4/11：GitHub PR 讨论评论 → note_hook_pr，内容键=评论 id，issue_id≠PR 号。"""
    from src.domains.runtime.pipeline.event_pipeline import resolve_issue_id
    payload = {
        "action": "created",
        "issue": {"number": 42, "title": "T",
                  "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/42"}},
        "comment": {"id": 99001, "body": "PTAL"},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }
    evt = _norm("github", payload, "issue_comment")
    assert evt["type"] == "note_hook_pr"
    assert evt["canonical_content_key"] == "99001"
    assert evt["canonical_object_family"] == "pr"
    assert resolve_issue_id(evt["payload"]) == ""


def test_github_plain_issue_comment_stays_issue_comment():
    """断言 11 回归：同仓给 Issue 发评论仍为 issue_comment。"""
    payload = {
        "action": "created",
        "issue": {"number": 7, "title": "plain"},
        "comment": {"id": 99002, "body": "hi"},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }
    evt = _norm("github", payload, "issue_comment")
    assert evt["type"] == "issue_comment"
    assert evt["canonical_content_key"] == "99002"
    assert evt["canonical_object_family"] == "issue"


def test_canonical_body_fallback_chain_read_by_guard():
    """断言 3（读对字段）：GitHub/Gitee 正文回退链经 canonical_body 被守卫读到。"""
    from src.domains.runtime.pipeline.event_pipeline import _issue_description_text

    marker = "<!-- grape-auto-comment -->\nbody"
    evt = _norm("github", {
        "action": "edited",
        "issue": {"number": 3, "body": marker},
        "changes": {"body": {"from": "old"}},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }, "issues")
    assert evt["canonical_body"] == marker
    assert _issue_description_text(evt["payload"]) == marker

    evt2 = _norm("gitee", {
        "action": "edit",
        "issue": {"number": 3, "body": marker},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }, "Issue Hook")
    assert evt2["canonical_body"] == marker


def test_raw_action_written_by_single_canonical_exit():
    """断言 10：两家族 merge 的 `_raw_action` 都由 canonical 出口统一写出。"""
    gitee = _norm("gitee", {
        "action": "merge", "pull_request": {"title": "MR"},
        "repository": {"full_name": "o/r"}, "sender": {"login": "u"},
    }, "Merge Request Hook")
    gitcode = _norm("gitcode", {
        "action": "merge", "object_attributes": {"action": "merge"},
        "repository": {"full_name": "o/r"}, "user": {"username": "u"},
    }, "Merge Request Hook")
    assert gitee["type"] == gitcode["type"] == "pull_request_merged"
    assert gitee["payload"]["_raw_action"] == "merge"
    assert gitcode["payload"]["_raw_action"] == "merge"


def test_platform_cards_load_all_five_declaration_slots():
    """上线前四张卡各跑一次 get_platform_card 自检（声明位非空/可读）。"""
    from src.domains.runtime.vcs.platform_card import get_platform_card
    for provider in ("gitcode", "github", "gitlab", "gitee"):
        card = get_platform_card(provider)
        assert card is not None, provider
        assert card.webhook_action_map, provider
        assert card.webhook_body_paths, provider
        assert card.webhook_content_key_paths, provider
        assert card.webhook_object_family_paths, provider
        assert card.webhook_redact_keys, provider


def test_unknown_action_map_event_type_fails_closed():
    """新增卡键先过 schema 校验：动作词表值必须是登记的事件类型。"""
    from src.domains.runtime.vcs.platform_card import (
        build_platform_card, PlatformCardError,
    )
    with pytest.raises(PlatformCardError):
        build_platform_card("badcard", {
            "host": "bad.example.com",
            "webhook_action_map": {"issue": {"open": "issueOpenedTypo"}},
        })


@pytest.mark.parametrize(
    ("provider", "header_key", "header_value", "expected_source"),
    [
        ("gitcode", "X-GitCode-Event", "issue_opened", "gitcode"),
        ("github", "X-GitHub-Event", "issues", "github"),
        ("gitlab", "X-Gitlab-Event", "Issue Hook", "gitlab"),
        ("gitee", "X-Gitee-Event", "Issue Hook", "gitee"),
    ],
)
def test_internal_trigger_contract_uses_card(provider, header_key, header_value,
                                             expected_source):
    """断言 13（批次 1）：内部同步触发按平台卡构造，source=provider。"""
    from src.domains.runtime.issues_center import _internal_issue_trigger_contract

    payload, headers = _internal_issue_trigger_contract(
        provider, "o", "r", 7, "T", "u")
    assert headers.get(header_key) == header_value
    assert payload.get("_grape_internal_trigger") is True
    _header, _source = adapter.get_event_header(headers)
    assert _source == expected_source
    evt = adapter.normalize_event(json.dumps(payload).encode(), _header, _source)
    assert evt["source"] == expected_source
    assert evt["type"] == "issue_opened"


def test_e7_platform_row_readable_in_event_domain(monkeypatch):
    """断言 20：平台行经域感知引擎可读，两个 bot 名单函数都返回新值。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool

    from src.kernel.persistence.models_platform_object import Base, RepoPlatformModel
    from src.domains.mgmt import user as mgmt_user
    from src.domains.mgmt.user import db as udb

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(RepoPlatformModel(id="p1", provider="gitee", source="manual",
                                bot_username="new_gitee_bot"))
        s.commit()

    monkeypatch.setattr(
        "src.kernel.persistence.engine.get_domain_engine",
        lambda domain: engine)
    udb._global_bot_cache.clear()

    assert udb.get_global_bot_usernames_for("gitee") == ["new_gitee_bot"]
    assert "new_gitee_bot" in udb.get_all_bot_usernames()

def test_github_pr_review_comment_stays_pr_comment():
    """对象族不应把无 issue 对象的 PR review comment 降成 issue_comment。"""
    payload = {
        "action": "created",
        "pull_request": {"number": 42, "title": "T"},
        "comment": {"id": 99003, "body": "inline"},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }
    evt = _norm("github", payload, "pull_request_review_comment")
    assert evt["type"] == "note_hook_pr"
    assert evt["canonical_content_key"] == "99003"


def test_gitcode_note_hook_object_family_from_card():
    """GitCode Note Hook 的 PR/issue 归属由卡对象族声明位判定。"""
    pr = _norm("gitcode", {
        "object_attributes": {"noteable_type": "MergeRequest", "id": 501, "note": "x"},
        "comment": {"id": 501, "body": "x"},
        "repository": {"full_name": "o/r"}, "user": {"username": "u"},
    }, "Note Hook")
    issue = _norm("gitcode", {
        "object_attributes": {"noteable_type": "Issue", "id": 502, "note": "x"},
        "comment": {"id": 502, "body": "x"},
        "repository": {"full_name": "o/r"}, "user": {"username": "u"},
    }, "Note Hook")
    assert pr["type"] == "note_hook_pr"
    assert pr["canonical_object_family"] == "pr"
    assert issue["type"] == "issue_comment"
    assert issue["canonical_object_family"] == "issue"

# ── 已合并 PR 上的后续动作不得折叠成 merge（Issue #5302 复审 Required）──────────
# payload 里 pull_request.merged 合并后一直为 true；按 `or merged` 归类时
# labeled/edited/reopened 全部变成 pull_request_merged，命中默认规则
# ("pull_request_merged", "merge", allow) 就会重跑合并流程。
@pytest.mark.parametrize("action", ["labeled", "unlabeled", "edited", "reopened"])
def test_github_merged_pr_later_actions_are_not_merged(action):
    payload = {
        "action": action,
        "pull_request": {"number": 42, "title": "T", "merged": True,
                         "base": {"ref": "main"}},
        "label": {"name": "x"},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }
    evt = _norm("github", payload, "pull_request")
    assert evt["type"] != "pull_request_merged", (
        f"{action} 落在已合并 PR 上被归成 merged：{evt['type']}")
    assert evt["canonical_action"] != "merge", (
        f"{action} 的 canonical action 被折叠成 merge：{evt['canonical_action']}")


def test_github_closed_merged_pr_is_still_merged():
    """收窄不能把真正的合并信号弄丢：closed + merged 仍是 pull_request_merged。"""
    evt = _norm("github", {
        "action": "closed",
        "pull_request": {"number": 42, "title": "T", "merged": True,
                         "base": {"ref": "main"}},
        "repository": {"full_name": "o/r"},
        "sender": {"login": "u"},
    }, "pull_request")
    assert evt["type"] == "pull_request_merged"
    assert evt["canonical_action"] == "merge"


def test_gitcode_merge_action_stays_merged():
    """GitCode/Gitee 用 action=merge 表达合并，必须仍是 pull_request_merged。"""
    evt = _norm("gitcode", {
        "action": "merge",
        "object_attributes": {"iid": 42, "title": "T", "action": "merge",
                              "state": "merged", "target_branch": "main"},
        "repository": {"full_name": "o/r"},
        "user": {"username": "u"},
    }, "Merge Request Hook")
    assert evt["type"] == "pull_request_merged"
    assert evt["canonical_action"] == "merge"


def test_gitlab_merged_mr_follow_up_action_is_not_merged():
    """已合并 MR 上的 update（state 仍为 merged）不得归成 PR_MERGED。"""
    evt = _norm("gitlab", {
        "object_kind": "merge_request",
        "object_attributes": {"iid": 42, "title": "T", "action": "update",
                              "state": "merged", "target_branch": "main"},
        "project": {"path_with_namespace": "o/r"},
        "user": {"username": "u"},
    }, "Merge Request Hook")
    assert evt["type"] != "pull_request_merged"
    assert evt["canonical_action"] != "merge"


def test_object_family_fallback_uses_single_enum():
    """I3：无声明位命中时按事件类型兜底，PR 族也必须写 ``pr``（消费方只认它）。"""
    from src.domains.runtime.vcs import canonical

    pr_evt = canonical.build_canonical("not-a-platform", {"type": "pull_request_updated", "payload": {}})
    assert pr_evt["canonical_object_family"] == "pr", pr_evt["canonical_object_family"]
    issue_evt = canonical.build_canonical("not-a-platform", {"type": "issue_opened", "payload": {}})
    assert issue_evt["canonical_object_family"] == "issue", issue_evt["canonical_object_family"]
    push_evt = canonical.build_canonical("not-a-platform", {"type": "push", "payload": {}})
    assert push_evt["canonical_object_family"] == "", push_evt["canonical_object_family"]


def test_builtin_card_webhook_defaults_come_from_card_defaults():
    """A8：建卡默认值必须引用 card_defaults 同一常量对象，不能再写字面量副本。"""
    from src.domains.runtime.vcs import card_defaults
    from src.domains.runtime.vcs import platform_card as pc

    pairs = (
        ("webhook_body_paths", "DEFAULT_BODY_PATHS"),
        ("webhook_content_key_paths", "DEFAULT_CONTENT_KEY_PATHS"),
        ("webhook_redact_keys", "DEFAULT_REDACT_KEYS"),
    )
    for key, const_name in pairs:
        const = getattr(card_defaults, const_name, None)
        assert const is not None, f"card_defaults.{const_name} 未定义（默认源缺少该声明位）"
        assert pc._DEFAULT_WEBHOOK_PATHS[key] == const, key
        assert pc._DEFAULT_WEBHOOK_PATHS[key] is const, (
            f"{key} 必须是 card_defaults 的同一对象（写字面量副本会静默分叉）")
        for provider, raw in pc._DEFAULT_CARDS_RAW.items():
            assert tuple(raw.get(key) or ()) == tuple(const), (provider, key)
