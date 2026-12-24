import inspect

import pytest


def _strip_comments(src: str) -> str:
    return "\n".join(ln.split("#")[0] for ln in src.splitlines())


_GUARDED_FUNCS = (
    "_fetch_issue_assignee",
    "_fetch_issue_title_via_api",
    "fetch_issue_via_vcs",
    "_sync_issue_comments_to_conversation",
    "_post_subtask_completion_to_parent",
    "_post_all_subtasks_done",
    "_notify_scene_precheck_failure",
)


@pytest.mark.parametrize("fname", _GUARDED_FUNCS)
def test_w11_issue_io_branchless_structure(fname):
    from src.domains.runtime.pipeline import event_pipeline as ep
    fn = getattr(ep, fname, None)
    assert fn is not None, f"{fname} 缺失"
    src = _strip_comments(inspect.getsource(fn))
    for forbidden in ("https://gitcode.com/api/v5", "get_repo_token_with_refresh",
                      "_is_github_repo"):
        assert forbidden not in src, (
            f"{fname} 仍含旧平台二分锚点 {forbidden!r}——"
            f"应改走卡驱动 helper（_vcs_get_issue/_list_issue_comments_card/"
            f"_post_issue_comment_ledgered）")


def test_w11_legacy_gitcode_comment_entry_retired():
    from src.domains.runtime.pipeline import event_pipeline as ep
    assert not hasattr(ep, "_gitcode_post_issue_comment_ledgered"), (
        "旧 _gitcode_post_issue_comment_ledgered 仍在场——回帖必须唯一走 "
        "_post_issue_comment_ledgered")


def test_w11_engine_401_dedup_uses_card_reader():
    from src.domains.runtime.engine import service
    src = _strip_comments(inspect.getsource(service._fetch_issue_comments))
    assert "_list_issue_comments_card" in src
    assert "gitcode.com/api/v5" not in src
    assert 'repo_key.startswith("github:")' not in src
    fail_task_src = _strip_comments(inspect.getsource(service.fail_task)) \
        if hasattr(service, "fail_task") else ""
    if fail_task_src:
        assert '"GitCode"' not in fail_task_src, "401 回帖正文仍写死 GitCode"


def test_w11_gitee_issue_read_via_card(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.vcs.api_client import VcsApiClient

    calls = {}

    def _fake_request(self, method, path, data=None, form=False, **kw):
        calls.update(provider=self.provider, method=method, path=path, token=self.token)
        return {"title": "gitee issue title", "state": "open", "assignee": {"login": "alice"}}

    monkeypatch.setattr(VcsApiClient, "_request", _fake_request)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_token_with_refresh",
                        lambda repo_key="": "tok-gitee", raising=False)

    state, data = ep.fetch_issue_via_vcs("gitee:tester/livefire-s61", "IKTEST1")
    assert state == "exists", (state, data)
    assert data.get("title") == "gitee issue title"
    assert calls["provider"] == "gitee"
    assert "IKTEST1" in calls["path"]
    assert "issues/IKTEST1" in calls["path"]

    assert ep._fetch_issue_assignee("gitee:tester/livefire-s61", "IKTEST1") == "alice"
    assert ep._fetch_issue_title_via_api(
        "gitee:tester/livefire-s61", "IKTEST1") == "gitee issue title"


def test_w11_gitlab_issue_read_via_card(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.vcs.api_client import VcsApiClient

    calls = {}

    def _fake_request(self, method, path, data=None, form=False, **kw):
        calls.update(provider=self.provider, path=path)
        return {"title": "gitlab issue title", "state": "opened"}

    monkeypatch.setattr(VcsApiClient, "_request", _fake_request)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_token_with_refresh",
                        lambda repo_key="": "tok-gitlab", raising=False)

    state, data = ep.fetch_issue_via_vcs("gitlab:group/proj", "42")
    assert state == "exists"
    assert data.get("title") == "gitlab issue title"
    assert calls["provider"] == "gitlab"
    assert "/projects/group%2Fproj/issues/42" in calls["path"]


def test_w11_parent_comment_uses_card_writer(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep

    posted = []

    def _fake_post(repository, issue_num, comment, bot_token, repo_key="", origin_task=""):
        posted.append((repository, str(issue_num), repo_key))

    monkeypatch.setattr(ep, "_post_issue_comment_ledgered", _fake_post)
    ep._post_subtask_completion_to_parent(
        "tester/livefire-s61", "1", "2", "done", "tok",
        repo_key="gitee:tester/livefire-s61")
    ep._post_all_subtasks_done(
        "tester/livefire-s61", "2",
        [{"issue_id": "#1", "stage": "done"}], "tok",
        repo_key="gitee:tester/livefire-s61")
    assert posted == [
        ("tester/livefire-s61", "2", "gitee:tester/livefire-s61"),
        ("tester/livefire-s61", "2", "gitee:tester/livefire-s61"),
    ]


def test_w11_comment_sync_uses_card_reader():
    from src.domains.runtime.pipeline import event_pipeline as ep
    src = _strip_comments(inspect.getsource(ep._sync_issue_comments_to_conversation))
    assert "_list_issue_comments_card" in src
    assert "urllib.request" not in src
    assert "_github_list_issue_comments" not in src


def test_w11_list_comments_card_gitee(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.vcs.api_client import VcsApiClient

    calls = {}

    def _fake_request(self, method, path, data=None, form=False, **kw):
        calls.update(provider=self.provider, method=method, path=path)
        return [{"body": "[QA Agent] hi"}]

    monkeypatch.setattr(VcsApiClient, "_request", _fake_request)
    out = ep._list_issue_comments_card(
        "gitee:tester/livefire-s61",
        "tester/livefire-s61", "IKTEST1", "tok-gitee")
    assert out == [{"body": "[QA Agent] hi"}]
    assert calls["provider"] == "gitee"
    assert "issues/IKTEST1/comments" in calls["path"]
