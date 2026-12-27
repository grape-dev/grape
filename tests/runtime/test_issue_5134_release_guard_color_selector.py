import json

from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.domains.runtime.vcs import release_guard
import src.api.git_repo_api as git_repo_api


TASK_ISSUE = 5134

_COLOR_BODY = """## 用户反馈

- 原文：评论正文含 CSS 色值 `#F8F9FB` 时发布返回 409；白色 `#fff`、八位色值
  `#11223344` 也应正常放行。
- 背景色 #333 与文字色 #F8F9FB 均为正文样例。
"""

_CSS_BODY = """## 样式说明

#app { color: #fff; background: #F8F9FB; }
#nav .item { color: #333; }
#2col 是数值前导的选择器形态。
"""


def _user(**kw):
    base = {"id": 1, "username": "bot", "auth_type": "session_token",
            "agent_type": "coding", "session_key": "t_5134", "repo_key": "gitcode:o/hello"}
    base.update(kw)
    return base


def _wire(monkeypatch):
    calls = []
    monkeypatch.setattr(git_repo_api, "_vcs_req",
                        lambda *a, **k: calls.append((a, k)) or {"id": 999, "body": "ok"})
    monkeypatch.setattr("src.domains.runtime.vcs.git_repo_support._vcs_req", lambda *a, **k: calls.append((a, k)) or {"id": 999, "body": "ok"})
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda user: TASK_ISSUE)
    return calls



def test_body_color_values_do_not_become_subject():
    assert release_guard.first_issue_anchor(_COLOR_BODY) is None
    assert release_guard.first_issue_anchor("#F8F9FB 是背景色") is None
    assert release_guard.first_issue_anchor("## #F8F9FB 配色标题") is None
    assert release_guard.first_issue_anchor("#11223344 是八位色值") is None
    assert release_guard.first_issue_anchor("#fff 是白色") is None
    assert release_guard.first_issue_anchor("背景色 #333，文字 #333") is None


def test_body_with_color_values_passes_consistency():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, target_issue=TASK_ISSUE, body=_COLOR_BODY,
        operation="issues comment #5134")
    assert ok, msg


def test_body_color_comment_is_written(monkeypatch):
    calls = _wire(monkeypatch)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _user()
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/git-repo/o/hello/issues/5134/comments",
            json={"body": _COLOR_BODY})
        assert resp.status_code == 200, resp.text
        assert calls
        assert calls[0][0][4]["body"] == _COLOR_BODY
    finally:
        app.dependency_overrides.clear()



def test_body_css_selectors_do_not_become_subject():
    assert release_guard.first_issue_anchor(_CSS_BODY) is None
    assert release_guard.first_issue_anchor("#app 选择器") is None
    assert release_guard.first_issue_anchor("#nav .item 选择器") is None
    assert release_guard.first_issue_anchor("#2col 选择器") is None


def test_body_with_css_selectors_passes_consistency():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, target_issue=TASK_ISSUE, body=_CSS_BODY,
        operation="issues update #5134")
    assert ok, msg


def test_title_color_values_do_not_become_refs():
    assert release_guard.first_issue_ref("style: #F8F9FB 配色") is None
    assert release_guard.first_issue_ref("style: #fff 配色") is None
    assert release_guard.first_issue_ref("style: #11223344 配色") is None
    assert release_guard.first_issue_ref("style: #112233 配色") is None
    assert release_guard.first_issue_ref("背景色 #333") is None
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="style: #11223344 配色", operation="pulls create")
    assert ok, msg


def test_title_css_selectors_do_not_become_refs():
    assert release_guard.first_issue_ref("style: #app 样式") is None
    assert release_guard.first_issue_ref("style: #nav .item 样式") is None
    assert release_guard.first_issue_ref("style: #2col 样式") is None
    assert release_guard.first_issue_ref("token #123abc 片段") is None
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="style: #nav .item 样式", operation="pulls create")
    assert ok, msg


def test_css_selector_token_not_truncated_at_hyphen():
    assert release_guard.first_issue_ref("fix: #123-item 样式修复") is None
    assert release_guard.first_issue_ref("fix: #333-暗色 配色") is None
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="fix: #123-item 样式修复", operation="pulls create")
    assert ok, msg


def test_real_issue_with_hyphen_suffix_preserved():
    assert release_guard.first_issue_ref("feat #9999-修复") == 9999
    assert release_guard.first_issue_ref("fix #9999-fix") == 9999
    assert release_guard.first_issue_ref("fix: #5134-followup") == 5134
    ok, _ = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="feat #9999-修复", operation="pulls create")
    assert not ok


def test_english_color_word_suffix_not_overbroad():
    cases = {
        "fix: #711 background job": 711,
        "fix: #239 border case": 239,
        "fix: #712 fill the gap": 712,
        "#711 shadow DOM": 711,
        "fix border #239": 239,
        "fix shadow #711": 711,
        "fix color #239": 239,
    }
    for title, expected in cases.items():
        assert release_guard.first_issue_ref(title) == expected, title
        ok, _ = release_guard.check_issue_consistency(
            task_issue=TASK_ISSUE, title=title, operation="pulls create")
        assert not ok, title


def test_english_css_declaration_prefix_still_excluded():
    assert release_guard.first_issue_ref("background: #333") is None
    assert release_guard.first_issue_ref("color: #239") is None
    assert release_guard.first_issue_ref("border: #239") is None


def test_three_digit_color_backward_context_excluded():
    assert release_guard.first_issue_ref("style: #333 配色") is None
    assert release_guard.first_issue_ref("#333 是色值") is None
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="style: #333 配色", operation="pulls create")
    assert ok, msg


def test_plain_color_name_does_not_relax_three_digit_title_ref():
    for title in ("#333 是灰色", "#333 为灰色", "feat #333 白色主题适配",
                  "fix: #123 红色告警文案", "灰色 #333 前置语境"):
        assert release_guard.first_issue_ref(title) is not None, title
        ok, _ = release_guard.check_issue_consistency(
            task_issue=TASK_ISSUE, title=title, operation="pulls create")
        assert not ok, title
    for title in ("style: #333 配色", "背景色 #333 调整"):
        assert release_guard.first_issue_ref(title) is None, title
        ok, _ = release_guard.check_issue_consistency(
            task_issue=TASK_ISSUE, title=title, operation="pulls create")
        assert ok, title


def test_three_digit_no_context_boundary_kept_as_issue():
    assert release_guard.first_issue_ref("feat: #333") == 333
    ok, _ = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="feat: #333 修复", operation="pulls create")
    assert not ok


def test_color_context_words_respect_boundaries():
    for title in ("角色 #239", "特色 #239", "出彩 #239", "multicolor #239"):
        assert release_guard.first_issue_ref(title) == 239, title
        ok, _ = release_guard.check_issue_consistency(
            task_issue=TASK_ISSUE, title=title, operation="pulls create")
        assert not ok, title



def test_cross_issue_body_subject_still_blocks():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, target_issue=TASK_ISSUE,
        body="Issue #9999 — 整篇正文来自另一个会话", operation="issues comment #5134")
    assert not ok
    assert "#9999" in msg and str(TASK_ISSUE) in msg


def test_cross_issue_title_ref_still_blocks():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="feat: #9999 串写标题", operation="pulls create")
    assert not ok
    assert "#9999" in msg and str(TASK_ISSUE) in msg



def test_anchor_block_message_splits_cause_and_echoes_token():
    ok, msg, reason = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, target_issue=TASK_ISSUE,
        body="Issue #9999 — 另一个会话的正文", operation="issues comment #5134",
        with_reason=True)
    assert not ok and reason == release_guard.REASON_ANCHOR
    assert "正文主语不一致" in msg
    assert "疑似暂存文件被其他会话覆写" in msg
    assert "Issue #9999" in msg


def test_title_block_message_splits_cause_and_echoes_token():
    ok, msg, reason = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="feat: #9999 串写标题", operation="pulls create",
        with_reason=True)
    assert not ok and reason == release_guard.REASON_TITLE
    assert "标题主语不一致" in msg
    assert "疑似暂存标题被其他会话覆写" in msg
    assert "`#9999`" in msg



def test_real_issue_refs_preserved():
    assert release_guard.first_issue_ref("feat: #2225 修复") == 2225
    assert release_guard.first_issue_ref("fix: #239 回归") == 239
    assert release_guard.first_issue_ref("feat: #5134 修复") == 5134
    assert release_guard.first_issue_ref("Issue #2085 — 正文") == 2085
    assert release_guard.first_issue_anchor("Issue #239：三位的真实单号") == 239


def test_matching_title_passes():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="feat: #5134 排除色值误判", operation="pulls create")
    assert ok, msg



def test_title_color_pull_create_forwarded(monkeypatch):
    calls = _wire(monkeypatch)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _user()
    try:
        client = TestClient(app)
        title = "style: #11223344 配色"
        resp = client.post(
            "/api/git-repo/o/hello/pulls",
            json={"title": title, "head": "h", "base": "b", "body": ""})
        assert resp.status_code == 200, resp.text
        assert calls
        forwarded = json.dumps(calls[0][0][4], ensure_ascii=False)
        assert title in forwarded
    finally:
        app.dependency_overrides.clear()


def test_title_cross_issue_pull_create_blocks(monkeypatch):
    calls = _wire(monkeypatch)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _user()
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/git-repo/o/hello/pulls",
            json={"title": "feat: #9999 串写标题", "head": "h", "base": "b", "body": ""})
        assert resp.status_code == 409
        assert calls == []
    finally:
        app.dependency_overrides.clear()
