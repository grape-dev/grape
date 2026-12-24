import json
import os
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))


def _make_mock_urlopen(captured, existing_comments=None):
    _existing = json.dumps(existing_comments or []).encode()

    class _MockResp:
        def __init__(self, data=b'{"id":1}'):
            self._data = data

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def _mock(req, timeout=15):
        if req.data:
            captured["body"] = json.loads(req.data.decode())["body"]
            captured["url"] = req.full_url
            return _MockResp()
        return _MockResp(_existing)

    return _mock



class TestPostCommentViaProviderAgentType:

    def test_passes_real_agent_type_to_post_result(self):
        from src.kernel.token_resolver import _post_comment_via_provider
        captured = {}

        class _FakeProvider:
            provider_name = "gitcode"

        with patch("src.kernel.repo_key.from_repo_key", return_value="test/repo"), \
             patch("src.domains.runtime.pipeline.event_pipeline._is_github_repo", return_value=False), \
             patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_comment_via_provider(
                _FakeProvider(), "gitcode:test/repo", "42",
                "任务已完成。", "fake_token", "vod"
            )
        assert "[VOD Agent]" in captured["body"], \
            f"应显示真实身份 [VOD Agent]，实际: {captured.get('body')}"
        assert "[AGENT Agent]" not in captured["body"], \
            "不应出现 [AGENT Agent] 占位前缀"

    def test_default_agent_type_still_works(self):
        from src.kernel.token_resolver import _post_comment_via_provider
        captured = {}

        class _FakeProvider:
            provider_name = "gitcode"

        with patch("src.kernel.repo_key.from_repo_key", return_value="test/repo"), \
             patch("src.domains.runtime.pipeline.event_pipeline._is_github_repo", return_value=False), \
             patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_comment_via_provider(
                _FakeProvider(), "gitcode:test/repo", "42",
                "done", "fake_token"
            )
        assert "[AGENT Agent]" in captured["body"]



class TestPostResultToIssueConclusion:

    def test_structured_json_conclusion_extracted(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        result_text = json.dumps({
            "actions": ["fixed bug"],
            "conclusion": "已修复占位评论问题",
            "artifacts": ["PR #1"],
        })
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_issue("test/repo", "5", result_text, "fake_token", "vod", agent_result=False)
        assert "已修复占位评论问题" in captured["body"]
        assert "[VOD Agent]" in captured["body"]

    def test_plain_text_result_preserved(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        result_text = "已修复 bug，测试通过。"
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_issue("test/repo", "5", result_text, "fake_token", "coding", agent_result=False)
        assert "已修复 bug，测试通过。" in captured["body"]
        assert "任务已完成。" not in captured["body"], \
            "有效 result_text 不应被占位文案覆盖"

    def test_empty_result_uses_clean_fallback(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_issue("test/repo", "5", "", "fake_token", "vod", agent_result=False)
        assert "body" not in captured, \
            "result_text 为空时应跳过回帖，不应发出占位文案"

    def test_json_without_conclusion_uses_fallback(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        result_text = '{"foo": "bar"}'
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_issue("test/repo", "5", result_text, "fake_token", "sre", agent_result=False)
        assert "body" not in captured, \
            "无 conclusion 的 JSON 产出应跳过回帖，不应发出占位文案"

    def test_marker_stripped_from_conclusion(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        result_text = "修复完成\n<!-- grape-auto-comment -->"
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_issue("test/repo", "5", result_text, "fake_token", "vod", agent_result=False)
        assert "修复完成" in captured["body"]
        assert captured["body"].count("<!-- grape-auto-comment -->") == 1, \
            "body 中应仅有一个 grape-auto-comment marker"



class TestPostResultToIssueDedup:

    def test_skip_when_agent_already_posted(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        existing = [
            {"body": "[VOD Agent] 已完成需求分析，详见 spec。"},
        ]
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured, existing)):
            _post_result_to_issue("test/repo", "5", "some result", "fake_token", "vod", agent_result=False)
        assert "body" not in captured, \
            "Agent 已发评论时系统不应补发（不应触发 POST）"

    def test_post_when_agent_did_not_post(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        existing = [
            {"body": "[issue agent] 已完成可开发性分析，详见 spec。"},
        ]
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured, existing)):
            _post_result_to_issue("test/repo", "5", "done", "fake_token", "vod", agent_result=False)
        assert "body" in captured, "Agent 未发评论时系统应补发"
        assert "[VOD Agent]" in captured["body"]

    def test_skip_when_no_existing_comments(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured, [])):
            _post_result_to_issue("test/repo", "5", "done", "fake_token", "coding", agent_result=False)
        assert "body" in captured
        assert "[CODING Agent]" in captured["body"]


class TestCompleteTaskFallback:

    def test_fallback_text_no_agent_agent(self):
        import inspect
        from src.domains.runtime.engine import service as _svc
        src = inspect.getsource(_svc.complete_task) + "".join(
            inspect.getsource(f) for f in (_svc.COMPLETE_TASK_STAGE_FUNCS + _svc.COMPLETE_TASK_STAGE_HELPERS))
        assert "任务已完成（" not in src, \
            "complete_task 不应再使用「任务已完成（xxx agent）」占位文案"
        assert "任务已完成。" not in src, \
            "complete_task 不应再使用「任务已完成。」占位文案（Issue #679：空则跳过）"
        assert "_agent_type" in src, "complete_task 应引用 _agent_type"

    def test_post_comment_via_provider_no_hardcoded_agent(self):
        import inspect
        from src.kernel.token_resolver import _post_comment_via_provider
        src = inspect.getsource(_post_comment_via_provider)
        assert '"agent", repo_key' not in src, \
            "_post_comment_via_provider 不应硬编码 agent_type=\"agent\""
        assert "agent_type, repo_key" in src, \
            "_post_comment_via_provider 应透传 agent_type 参数"



class TestIssue679SkipEmptyPosting:

    def test_pr_result_empty_skips_comment(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_pr
        captured = {}
        with patch("src.domains.runtime.pipeline.event_pipeline._is_github_repo", return_value=False), \
             patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_pr("test/repo", "33", "", "fake_token", "qa", agent_result=False)
        assert "body" not in captured, \
            "PR 回帖：result_text 为空时应跳过，不应发出占位文案"

    def test_pr_result_json_without_conclusion_skips_comment(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_pr
        captured = {}
        with patch("src.domains.runtime.pipeline.event_pipeline._is_github_repo", return_value=False), \
             patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_pr("test/repo", "33", '{"foo": "bar"}', "fake_token", "qa", agent_result=False)
        assert "body" not in captured, \
            "PR 回帖：无 conclusion 的 JSON 产出应跳过"

    def test_pr_result_plain_text_posts(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_pr
        captured = {}
        with patch("src.domains.runtime.pipeline.event_pipeline._is_github_repo", return_value=False), \
             patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_pr("test/repo", "33", "conclusion: 审查通过", "fake_token", "qa", agent_result=False)
        assert "body" in captured, "PR 回帖：纯文本正文应正常发布"
        assert "审查通过" in captured["body"]
        assert "任务已完成" not in captured["body"]

    def test_issue_result_json_conclusion_posts(self):
        from src.domains.runtime.pipeline.event_pipeline import _post_result_to_issue
        captured = {}
        result_text = json.dumps({"conclusion": "分析完成，评级 ready"})
        with patch("urllib.request.urlopen", side_effect=_make_mock_urlopen(captured)):
            _post_result_to_issue("test/repo", "5", result_text, "fake_token", "vod", agent_result=False)
        assert "分析完成，评级 ready" in captured["body"]
        assert "任务已完成" not in captured["body"]

    def test_service_handler_skips_empty_result_text(self):
        import inspect
        from src.domains.runtime.engine import service as _svc
        src = inspect.getsource(_svc.complete_task) + "".join(
            inspect.getsource(f) for f in (_svc.COMPLETE_TASK_STAGE_FUNCS + _svc.COMPLETE_TASK_STAGE_HELPERS))
        assert 'or "任务已完成。"' not in src, \
            "complete_task 不应再对 result_text 做「任务已完成。」兜底"
        assert "if _result_text:" in src, \
            "complete_task 应在 result_text 非空时才调用 post_issue_comment"
