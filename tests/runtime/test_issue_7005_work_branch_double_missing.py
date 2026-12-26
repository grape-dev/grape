import json
import os
import sqlite3
import sys
import threading
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from src.domains.runtime.agents import executor as ex

REPO_KEY = "gitcode:octo/issue7005"


def _run(env, declared, label="[Agent:coding] ", event_type="a2a_event"):
    with mock.patch(
            "src.domains.runtime.engine.repogit._read_scene_work_branch",
            return_value=declared), \
            mock.patch.object(ex.log, "warning") as warn, \
            mock.patch.object(ex.log, "info") as info:
        ex._apply_runtime_env_contract(
            env, event_type=event_type, repo_key=REPO_KEY,
            label=label, backend_name="opencode")
    texts = " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)
    infos = " ".join(str(c.args[0]) for c in info.call_args_list if c.args)
    return env, texts, infos


class TestDoubleMissingRuntime:

    def test_double_missing_coding_marks_source_and_warns(self):
        env, warn, _ = _run({"ISSUE_NUMBER": "7005"}, "")
        assert env.get("GRAPE_WORK_BRANCH_SOURCE") == "repo_default"
        assert "repo default" in warn

    def test_double_missing_qa_marks_source_and_warns(self):
        env, warn, _ = _run({"ISSUE_NUMBER": "7005"}, "", label="[Agent:qa] ")
        assert env.get("GRAPE_WORK_BRANCH_SOURCE") == "repo_default"
        assert "repo default" in warn

    def test_double_missing_vod_downgrades_to_info(self):
        env, warn, info = _run({"ISSUE_NUMBER": "7005"}, "", label="[Agent:vod] ")
        assert env.get("GRAPE_WORK_BRANCH_SOURCE") == "repo_default"
        assert "repo default" not in warn
        assert "repo default" in info

    def test_double_missing_spec_downgrades_to_info(self):
        env, warn, info = _run({"ISSUE_NUMBER": "7005"}, "", label="[Agent:spec] ")
        assert env.get("GRAPE_WORK_BRANCH_SOURCE") == "repo_default"
        assert "repo default" not in warn
        assert "repo default" in info


class TestBaselineEstablishedRegression:

    def test_declared_fills_missing_injection_clears_marker(self):
        env = {"ISSUE_NUMBER": "7005", "GRAPE_WORK_BRANCH_SOURCE": "repo_default"}
        env, warn, _ = _run(env, "dev")
        assert env["GRAPE_WORK_BRANCH"] == "dev"
        assert "missing from dispatch" in warn
        assert "GRAPE_WORK_BRANCH_SOURCE" not in env

    def test_declared_overrides_inconsistent_injection_clears_marker(self):
        env = {"ISSUE_NUMBER": "7005", "GRAPE_WORK_BRANCH": "main",
               "GRAPE_WORK_BRANCH_SOURCE": "repo_default"}
        env, warn, _ = _run(env, "dev")
        assert env["GRAPE_WORK_BRANCH"] == "dev"
        assert "inconsistent" in warn
        assert "GRAPE_WORK_BRANCH_SOURCE" not in env

    def test_consistent_injection_has_no_marker(self):
        env = {"ISSUE_NUMBER": "7005", "GRAPE_WORK_BRANCH": "dev"}
        env, warn, _ = _run(env, "dev")
        assert env["GRAPE_WORK_BRANCH"] == "dev"
        assert "GRAPE_WORK_BRANCH_SOURCE" not in env


def _resolve_fake(skill_name, repo_key="", user_id=0, allow_user=True):
    return 2754


def _scene_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.executescript("""
    CREATE TABLE devops_pipeline_scene (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id TEXT, name TEXT DEFAULT '',
        description TEXT DEFAULT '', nodes_json TEXT DEFAULT '[]', onboarding TEXT DEFAULT '',
        is_active INTEGER DEFAULT 1, repo_key TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        created_at TEXT DEFAULT '', advanced_options TEXT DEFAULT '{}'
    );
    """)
    import src.domains.mgmt.pipeline_config as pc
    monkeypatch.setattr(pc, "_SCENE_CACHE", {})
    monkeypatch.setattr(pc, "_db", lambda: (conn, threading.RLock()))
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "resolve_skill_id", _resolve_fake)
    return conn


class TestSceneRegistrationValidation:

    def test_scene_with_coding_node_and_no_work_branch_warns(self, monkeypatch):
        conn = _scene_db(monkeypatch)
        import src.domains.mgmt.pipeline_config as pc
        with mock.patch.object(pc.log, "warning") as warn:
            pc.create_custom_scene("sc-7005", "s", "", "gitcode:o/r",
                                   [{"tag": "coding", "skill": "coding-cli"}])
        texts = " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)
        assert "work_branch" in texts
        conn.close()

    def test_scene_with_work_branch_no_warning(self, monkeypatch):
        conn = _scene_db(monkeypatch)
        conn.execute(
            "INSERT INTO devops_pipeline_scene (scene_id, repo_key, nodes_json, "
            "advanced_options, is_active) VALUES ('sc-7005b','gitcode:o/r','[]',?,1)",
            (json.dumps({"work_branch": "dev"}),))
        import src.domains.mgmt.pipeline_config as pc
        with mock.patch.object(pc.log, "warning") as warn:
            pc.create_custom_scene("sc-7005b", "s", "", "gitcode:o/r",
                                   [{"tag": "coding", "skill": "coding-cli"}])
        texts = " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)
        assert "work_branch" not in texts
        conn.close()

    def test_scene_without_baseline_sensitive_nodes_no_warning(self, monkeypatch):
        conn = _scene_db(monkeypatch)
        import src.domains.mgmt.pipeline_config as pc
        with mock.patch.object(pc.log, "warning") as warn:
            pc.create_custom_scene("sc-7005c", "s", "", "gitcode:o/r",
                                   [{"tag": "vod", "skill": "vod-insight"}])
        texts = " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)
        assert "work_branch" not in texts
        conn.close()
