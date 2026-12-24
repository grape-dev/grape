import os
import sys
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.repo_key import enforce_repo_identity_env
from src.domains.runtime.agents import executor as ex
from src.domains.runtime.pipeline import event_pipeline as ep

REPO = "gitcode:owner/test-4819-identity"


def _warnings(callable_):
    captured = []
    with patch.object(ex.log, "warning",
                      lambda msg, *a, **k: captured.append(str(msg))):
        callable_()
    return " ".join(captured)


class TestEnforceRepoIdentityEnv:
    def test_mismatched_owner_name_converge_to_full_name(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "actorX",
               "REPO_NAME": "repo2"}
        changed = enforce_repo_identity_env(env, REPO)
        assert env["REPO_OWNER"] == "owner"
        assert env["REPO_NAME"] == "repo"
        assert env["REPO_FULL_NAME"] == "owner/repo"
        assert set(changed) == {"REPO_OWNER", "REPO_NAME"}

    def test_consistent_triad_is_untouched(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "owner",
               "REPO_NAME": "repo"}
        assert enforce_repo_identity_env(env, REPO) == []

    def test_no_repo_context_returns_empty(self):
        env = {}
        assert enforce_repo_identity_env(env, "chat:user-1") == []
        assert env == {}


class TestExecutorRepoIdentity:
    def test_mismatch_is_corrected_with_marker_and_warning(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "actorX",
               "REPO_NAME": "repo2", "ACCOUNT": "alice",
               "DEVOPS_EVENT_TYPE": "a2a_event", "GRAPE_ISSUE_ID": "43601",
               "GRAPE_WORK_BRANCH": "weekly-mys"}
        text = _warnings(lambda: ex._apply_runtime_env_contract(
            env, event_type="a2a_event", repo_key=REPO,
            label="[Agent:qa] ", backend_name="opencode"))
        assert env["REPO_OWNER"] == "owner" and env["REPO_NAME"] == "repo"
        assert env.get("REPO_IDENTITY_CORRECTED") == "1"
        assert "REPO_IDENTITY_INCONSISTENT" in text

    def test_consistent_triad_has_no_correction_marker(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "owner",
               "REPO_NAME": "repo", "ACCOUNT": "alice",
               "DEVOPS_EVENT_TYPE": "issue_opened", "GRAPE_ISSUE_ID": "1",
               "GRAPE_WORK_BRANCH": "weekly-mys"}
        _warnings(lambda: ex._apply_runtime_env_contract(
            env, event_type="issue_opened", repo_key=REPO,
            label="[Agent:issue] ", backend_name="opencode"))
        assert "REPO_IDENTITY_CORRECTED" not in env

    def test_missing_repo_name_still_filled(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "owner"}
        ex._fill_repo_identity_env(env, repo_key=REPO, label="[Agent:issue] ")
        assert env["REPO_NAME"] == "repo"
        assert env["REPO_OWNER"] == "owner"


class TestDispatchContract:
    def test_missing_issue_number_marked_and_logged(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "owner",
               "REPO_NAME": "repo"}
        captured = []
        with patch.object(
                ep.log, "warning",
                lambda msg, *a, **k: captured.append(
                    str(msg) + " " + " ".join(str(x) for x in a))):
            result = ep._validate_dispatch_env_contract(
                env, {"issue_id": "#4819"}, REPO, seq=123, agent_type="coding")
        assert result["missing"] == ["ISSUE_NUMBER"]
        assert env.get("GRAPE_DISPATCH_ENV_MISSING") == "ISSUE_NUMBER"
        assert "DISPATCH_ENV_CONTRACT_MISSING" in " ".join(captured)

    def test_mismatch_corrected_at_dispatch(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "actorX",
               "REPO_NAME": "repo2", "ISSUE_NUMBER": "4819"}
        captured = []
        with patch.object(
                ep.log, "warning",
                lambda msg, *a, **k: captured.append(
                    str(msg) + " " + " ".join(str(x) for x in a))):
            result = ep._validate_dispatch_env_contract(
                env, {"issue_id": "4819"}, REPO, seq=124, agent_type="coding")
        assert result["missing"] == []
        assert env["REPO_OWNER"] == "owner" and env["REPO_NAME"] == "repo"
        assert env.get("REPO_IDENTITY_CORRECTED") == "1"
        text = " ".join(captured)
        assert "DISPATCH_ENV_CONTRACT_CORRECTED" in text
        assert "DISPATCH_ENV_CONTRACT_MISSING" not in text

    def test_pr_subscription_pseudo_id_does_not_require_issue_number(self):
        env = {"REPO_FULL_NAME": "owner/repo", "REPO_OWNER": "owner",
               "REPO_NAME": "repo"}
        result = ep._validate_dispatch_env_contract(
            env, {"issue_id": "#pr_12_weekly-mys"}, REPO,
            seq=125, agent_type="qa")
        assert result["missing"] == []
        assert "GRAPE_DISPATCH_ENV_MISSING" not in env
