import inspect

from src.domains.runtime.pipeline.event_pipeline import (
    _inject_issue_pr_env,
    build_task_env,
    resolve_issue_card_id,
)

_TEST_REPO = "gitcode:owner/repo"


def _pr_sub_evt(pr_num=257, scene_id="default", issue_id=None, payload_pr_number=None):
    evt = {
        "type": "pull_request_opened",
        "issue_id": issue_id if issue_id is not None else f"#pr_{pr_num}_{scene_id}",
        "payload": {"pr_number": payload_pr_number} if payload_pr_number is not None else {},
    }
    if payload_pr_number is None:
        evt["_pr_sub_pr_number"] = pr_num
    return evt


class TestInjectIssuePrEnv:
    def test_pr_sub_no_linked_issue_explicitly_empty(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "", \
            f"ISSUE_NUMBER 应显式置空: {env.get('ISSUE_NUMBER')!r}"
        assert env.get("ISSUE_NUMBER_MISSING") == "1"
        assert "GRAPE_ISSUE_ID" not in env

    def test_pr_sub_injects_numeric_pr_number(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(pr_num=257), _TEST_REPO)
        assert env.get("PR_NUMBER") == "257"
        assert env["PR_NUMBER"].isdigit()

    def test_pr_sub_payload_pr_number_preferred(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(payload_pr_number=99), _TEST_REPO)
        assert env.get("PR_NUMBER") == "99"

    def test_pr_sub_pr_number_from_pseudo_issue_id(self):
        """#7498(45759)：_pr_sub_pr_number/payload 均缺失时，从伪 id 反解 PR 号兜底"""
        env = {}
        _inject_issue_pr_env(
            env,
            {"type": "a2a_event", "issue_id": "#pr_257_scene-1", "payload": {}},
            _TEST_REPO)
        assert env.get("PR_NUMBER") == "257"
        assert "PR_NUMBER_MISSING" not in env

    def test_pr_sub_unresolved_marks_missing(self):
        """#7498(45759)：PR 订阅上下文连伪 id 都反解不到号 → 显式缺号标记"""
        env = {}
        _inject_issue_pr_env(
            env,
            {"type": "a2a_event", "issue_id": "#pr_bad_scene", "payload": {}},
            _TEST_REPO)
        assert "PR_NUMBER" not in env
        assert env.get("PR_NUMBER_MISSING") == "1"
        assert env.get("PR_NUMBER_MISSING_REASON") == "pr_sub_unresolved"

    def test_numeric_issue_id_still_injected(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(issue_id="#528", payload_pr_number=257), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "528"
        assert env.get("PR_NUMBER") == "257"

    def test_plain_issue_number_from_payload(self):
        env = {}
        _inject_issue_pr_env(env, {"issue_id": "", "payload": {"issue_number": "66"}}, _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "66"

    def test_non_numeric_pr_number_not_injected(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(issue_id="#100", payload_pr_number="pr_abc"), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "100"
        assert "PR_NUMBER" not in env

    def test_hash_prefixed_numeric_pr_number_normalized(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(issue_id="#100", payload_pr_number="#257"), _TEST_REPO)
        assert env.get("PR_NUMBER") == "257"

    def test_empty_evt_injects_nothing(self):
        env = {}
        _inject_issue_pr_env(env, {}, _TEST_REPO)
        assert not any(k in env for k in ("ISSUE_NUMBER", "GRAPE_ISSUE_ID", "PR_NUMBER"))


class TestBuildTaskEnvNumericGuard:

    def test_pseudo_issue_number_not_injected(self):
        env = build_task_env(_TEST_REPO, "qa", "#pr_257_default",
                             issue_number="#pr_257_default", pr_number="")
        assert "ISSUE_NUMBER" not in env, f"重派路径不应注入伪 issue 编号: {env.get('ISSUE_NUMBER')}"

    def test_numeric_injected(self):
        env = build_task_env(_TEST_REPO, "qa", "#528",
                             issue_number="#528", pr_number="257")
        assert env.get("ISSUE_NUMBER") == "528"
        assert env.get("PR_NUMBER") == "257"

    def test_non_numeric_pr_number_not_injected(self):
        env = build_task_env(_TEST_REPO, "qa", "#528",
                             issue_number="528", pr_number="pr_257_default")
        assert env.get("ISSUE_NUMBER") == "528"
        assert "PR_NUMBER" not in env


class TestInjectionCallSitesUseHelper:

    def test_enqueue_pipeline_task_uses_helper(self):
        import src.domains.runtime.pipeline.event_pipeline as ep
        src_enqueue = inspect.getsource(ep._enqueue_pipeline_task)
        assert "_inject_issue_pr_env(" in src_enqueue, \
            "_enqueue_pipeline_task 应调用 _inject_issue_pr_env（Issue #528）"
        assert 'env_extra["ISSUE_NUMBER"] = str(_issue_num)' not in src_enqueue

    def test_execute_agent_inner_uses_helper(self):
        import src.domains.runtime.engine.direct_executor as de
        src_exec = inspect.getsource(de._execute_agent_inner)
        assert "_inject_issue_pr_env(" in src_exec, \
            "_execute_agent_inner 应调用 _inject_issue_pr_env（Issue #528）"
        assert 'env["ISSUE_NUMBER"] = str(issue_number)' not in src_exec
        assert 'env_extra["ISSUE_NUMBER"] = str(_issue_num)' not in src_exec


class TestResolveIssueCardIdGuard:

    def test_pseudo_id_returns_empty(self):
        assert resolve_issue_card_id(_TEST_REPO, "#pr_257_default") == ""

    def test_numeric_returns_card_id_or_empty(self):
        from src.kernel.session_manager import db as _db, db_lock as _dl
        with _dl:
            _db.cursor().execute("DELETE FROM issue WHERE repo_key=? AND issue_number=528", (_TEST_REPO,))
            _db.commit()
        assert resolve_issue_card_id(_TEST_REPO, "#528") == ""
