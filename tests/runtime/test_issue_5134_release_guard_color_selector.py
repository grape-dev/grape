"""Issue #5134：subject 解析不得把 `#RRGGBB` 色值 / CSS `#id` 选择器误判为 Issue 编号。

复现结论（目标分支 weekly-mys，改动前）：
- 正文路径 `first_issue_anchor` 已由 #4335 收窄为「`Issue`/`issues` 语境词引导」，
  `#F8F9FB` 单独出现不会命中锚点；
- 标题/通用引用路径 `first_issue_ref` 仍以 `#(\\d+)` 兜底，数字前导的十六进制色值
  （`#112233`、`#11223344`）与 `#123abc` 会被截断成 Issue 号，存在误判面。
两条路径都要覆盖：收窄 `first_issue_ref` 的裸 `#` 词元归类，正文路径补回归用例锁定。

验收：
1. 色值（`#F8F9FB` / `#fff` / `#11223344` / `#333`）不产生 Issue 引用，正常发布；
2. CSS 选择器（`#app` / `#nav .item` / `#2col`）不产生 Issue 引用，正常发布；
3. 真正的跨单引用（正文主语 / 标题裸引用）仍被 409 拦截；
4. 409 文案区分「主语不一致」与「疑似暂存被覆写」并回显命中 token；
5. 真实 Issue 号（含 3 位 `#239`）不被误伤。
"""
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
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(release_guard, "resolve_session_task_issue", lambda user: TASK_ISSUE)
    return calls


# ---------- 验收①：色值不产生正文主语 ----------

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
    """验收①（端点）：正文含色值的评论正常写入，无 409。"""
    calls = _wire(monkeypatch)
    app.dependency_overrides[get_current_user_or_api_key] = lambda: _user()
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/git-repo/o/hello/issues/5134/comments",
            json={"body": _COLOR_BODY})
        assert resp.status_code == 200, resp.text
        assert calls
    finally:
        app.dependency_overrides.clear()


# ---------- 验收②：CSS 选择器不产生正文主语 / 标题引用 ----------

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
    """验收②：标题 / 通用引用路径的裸 `#N` 兜底不再截断色值词元。"""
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


# ---------- 验收③：真正的跨单引用仍被拦截 ----------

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


# ---------- 验收④：409 文案分因并回显命中 token ----------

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


# ---------- 验收⑤：真实 Issue 号不被误伤 ----------

def test_real_issue_refs_preserved():
    assert release_guard.first_issue_ref("feat: #2225 修复") == 2225
    assert release_guard.first_issue_ref("fix: #239 回归") == 239
    assert release_guard.first_issue_ref("feat: #5134 修复") == 5134
    # 显式 Issue 语境优先于裸词元形态：`Issue #N` 永远按 Issue 号解析。
    assert release_guard.first_issue_ref("Issue #2085 — 正文") == 2085
    assert release_guard.first_issue_anchor("Issue #239：三位的真实单号") == 239


def test_matching_title_passes():
    ok, msg = release_guard.check_issue_consistency(
        task_issue=TASK_ISSUE, title="feat: #5134 排除色值误判", operation="pulls create")
    assert ok, msg