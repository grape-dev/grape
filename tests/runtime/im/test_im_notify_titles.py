"""待澄清 / 待审核通知卡片带上 Issue 标题与 PR 标题。

旧行为：卡片只有「🔎 需求待审核 · #1234」+ 仓库 + #号，用户得回平台才知道要审什么；
PR 只有在正文里出现编号，没有标题。
"""
import asyncio
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest  # noqa: E402

from src.domains.runtime.im import notify as N  # noqa: E402
from src.domains.runtime import issues_center as IC  # noqa: E402


def _fields(card):
    return [f for b in card.blocks if b.kind == "fields" for f in b.fields]


def test_card_carries_issue_and_pr_titles():
    card = N.build_card("pending_review", text="请审核确认以下交付审核点：…",
                        repo_key="gitcode:grape-dev/grape", issue_number=1234,
                        issue_title="给 CLI 加 --json 输出",
                        pr_titles=["#2432 feat(cli): add json output"])
    fields = dict(_fields(card))
    assert fields.get("📝 标题") == "给 CLI 加 --json 输出"
    assert fields.get("🔀 PR", "").startswith("#2432 feat(cli)")


def test_card_without_titles_keeps_old_shape():
    card = N.build_card("awaiting", text="问题", repo_key="gitcode:o/r", issue_number=7)
    fields = dict(_fields(card))
    assert "📝 标题" not in fields and "🔀 PR" not in fields


def test_long_titles_are_clipped():
    card = N.build_card("awaiting", text="问题", issue_title="标" * 200)
    assert len(dict(_fields(card))["📝 标题"]) <= 60


def test_payload_roundtrip_renders_titles():
    payload = N._make_payload("awaiting", "问题", "gitcode:o/r", 7, "", 1, "",
                              issue_title="需求标题", pr_titles=["#9 PR 标题"])
    assert set(payload) <= set(N._PAYLOAD_KEYS)
    card, text_card = N.build_cards_from_payload(payload)
    for c in (card, text_card):
        fields = dict(_fields(c))
        assert fields.get("📝 标题") == "需求标题"
        assert fields.get("🔀 PR") == "#9 PR 标题"


def test_payload_drops_blank_titles():
    payload = N._make_payload("awaiting", "问题", "", 0, "", 1, "",
                              issue_title="  ", pr_titles=["", "  "])
    assert payload["issue_title"] == "" and payload["pr_titles"] == []


# ---- PR 号解析与标题解析（不联网）----

@pytest.mark.parametrize("text,expect", [
    ("请看 PR #2432 的改动", [2432]),
    ("https://gitcode.com/o/r/pulls/88", [88]),
    ("https://gitlab.com/o/r/-/merge_requests/12", [12]),
    ("修复 !34 的问题", [34]),
    ("没有 PR 号", []),
])
def test_pr_number_parsing(text, expect):
    assert IC._pr_nums_from_notify_text(text) == expect


def test_pr_titles_skip_network_when_no_pr_number(monkeypatch):
    called = []

    def _client(_repo):
        called.append(_repo)
        return object()

    monkeypatch.setattr(IC, "_pr_vcs_client", _client)
    assert IC._resolve_pr_titles("gitcode:o/r", "纯文字，无 PR 号") == []
    assert called == []          # 没号就连客户端都不建


def test_pr_titles_best_effort(monkeypatch):
    class _Client:
        def get_pr(self, n):
            if n == 12:
                raise RuntimeError("boom")
            return {"title": f"PR-{n} 标题"}

    monkeypatch.setattr(IC, "_pr_vcs_client", lambda _r: _Client())
    titles = IC._resolve_pr_titles("gitcode:o/r", "PR #11 和 PR #12")
    assert titles == ["#11 PR-11 标题"]      # 12 取不到就跳过，不影响 11


# ---- 两条通知链真正把标题传下去（notify_user 打桩，不落 outbox）----

def _capture(monkeypatch):
    seen = []

    async def _fake_notify_user(user_id, kind, text, **kw):
        seen.append((kind, kw))
        return {"sent": ["feishu"], "failed": [], "skipped": {}}

    import src.domains.runtime.im.notify as _n
    monkeypatch.setattr(_n, "notify_user", _fake_notify_user)
    return seen


def test_awaiting_notify_passes_issue_title(monkeypatch):
    import src.domains.runtime.im.notify as _n
    captured = []

    async def _fake(user_id, kind, text, **kw):
        captured.append((kind, text, kw))
        return {"sent": ["feishu"], "failed": [], "skipped": {}}

    monkeypatch.setattr(_n, "notify_user", _fake)
    monkeypatch.setattr(IC, "_resolve_pr_titles", lambda _r, *t: ["#9 PR 标题"])
    monkeypatch.setattr(IC, "_im_notify_begin", lambda *a, **k: None)
    monkeypatch.setattr(IC, "_im_notify_counter", lambda *a, **k: None)

    asyncio.run(IC._run_awaiting_notify(None, None, 1, "", "", "需要补充复现步骤",
                                        "gitcode:o/r", 7, {},
                                        issue_title="需求标题"))
    kind, text, kw = captured[-1]
    assert kind == "awaiting"
    assert kw.get("issue_title") == "需求标题"
    assert kw.get("pr_titles") == ["#9 PR 标题"]


def test_pending_review_notify_passes_issue_title(monkeypatch):
    import src.domains.runtime.im.notify as _n
    captured = []

    async def _fake(user_id, kind, text, **kw):
        captured.append((kind, text, kw))
        return {"sent": ["feishu"], "failed": [], "skipped": {}}

    monkeypatch.setattr(_n, "notify_user", _fake)
    monkeypatch.setattr(IC, "_resolve_pr_titles", lambda _r, *t: ["#2432 PR 标题"])
    monkeypatch.setattr(IC, "_im_notify_begin", lambda *a, **k: None)
    monkeypatch.setattr(IC, "_im_notify_counter", lambda *a, **k: None)

    asyncio.run(IC._run_pending_review_notify(None, None, 1, "", "", "QA 通过，请确认合并",
                                              "PR #2432", "gitcode:o/r", 1234, {},
                                              issue_title="需求标题"))
    kind, text, kw = captured[-1]
    assert kind == "pending_review"
    assert kw.get("issue_title") == "需求标题"
    assert kw.get("pr_titles") == ["#2432 PR 标题"]