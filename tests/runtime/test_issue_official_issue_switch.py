import os
from unittest import mock

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.kernel.session_manager import db, db_lock
import src.api.feedback_issue_converter as conv


def _row(skill_scope="repo", feedback_kind="", skill_name="sk", repo_key="gitcode:o/r"):
    return {
        "id": 1, "repo_key": repo_key, "task_id": "t_x", "agent_type": "vod",
        "skill_name": skill_name, "skill_scope": skill_scope, "title": "t",
        "description": "d", "fail_summary": "", "event_seq": 9,
        "issue_id": None, "issue_number": "", "feedback_kind": feedback_kind,
    }



def test_c4_official_repo_const():
    assert conv._OFFICIAL_SKILLS_REPO.endswith("/grape-skills")
    owner, repo = conv._OFFICIAL_SKILLS_REPO.split("/", 1)
    assert owner and repo



def test_c1_official_skill_to_official_repo():
    with mock.patch.object(conv, "_official_skills_target",
                           return_value=("gitcode", "org", "grape-skills", "GB")):
        prov, owner, repo, token = conv._resolve_target(_row(skill_scope="official"))
    assert (prov, owner, repo, token) == ("gitcode", "org", "grape-skills", "GB")



def test_c9_c10_cli_platform_to_official():
    for kind in ("cli", "platform"):
        with mock.patch.object(conv, "_official_skills_target",
                               return_value=("gitcode", "org", "grape-skills", "GB")):
            prov, owner, repo, _ = conv._resolve_target(
                _row(skill_scope="", feedback_kind=kind))
        assert (prov, owner, repo) == ("gitcode", "org", "grape-skills")



def test_c8_repo_skill_to_own_repo():
    with mock.patch.object(conv, "_repo_target", return_value=("gitcode", "org", "repo")), \
         mock.patch.object(conv, "_repo_bot_token", return_value="RB"):
        prov, owner, repo, token = conv._resolve_target(_row(skill_scope="repo"))
    assert (prov, owner, repo, token) == ("gitcode", "org", "repo", "RB")



def test_c13_switch_default_enabled(monkeypatch):
    monkeypatch.delenv("GRAPE_FEEDBACK_OFFICIAL_ISSUE", raising=False)
    assert conv._feedback_official_issue_enabled() is True



def test_c11_switch_off_official_skipped(monkeypatch):
    with mock.patch.object(conv, "_feedback_official_issue_enabled", return_value=False), \
         mock.patch.object(conv, "_official_skills_target",
                           return_value=("gitcode", "org", "grape-skills", "GB")):
        res = conv._resolve_target(_row(skill_scope="official"))
    assert res == ("", "", "", "")


def test_c11_switch_off_cli_platform_skipped(monkeypatch):
    for kind in ("cli", "platform"):
        with mock.patch.object(conv, "_feedback_official_issue_enabled", return_value=False), \
             mock.patch.object(conv, "_official_skills_target",
                               return_value=("gitcode", "org", "grape-skills", "GB")):
            res = conv._resolve_target(_row(skill_scope="", feedback_kind=kind))
        assert res == ("", "", "", "")



def test_c12_switch_off_repo_still_own_repo(monkeypatch):
    with mock.patch.object(conv, "_feedback_official_issue_enabled", return_value=False), \
         mock.patch.object(conv, "_repo_target", return_value=("gitcode", "org", "repo")), \
         mock.patch.object(conv, "_repo_bot_token", return_value="RB"):
        res = conv._resolve_target(_row(skill_scope="repo"))
    assert res == ("gitcode", "org", "repo", "RB")
