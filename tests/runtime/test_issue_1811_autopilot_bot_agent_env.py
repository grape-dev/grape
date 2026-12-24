import json
import logging

import pytest

from src.domains.runtime.engine import scheduler

REPO_KEY = "gitcode:octo/issue1811"
REPOSITORY = "octo/issue1811"
EXEC_ID = 998181


def _patch_autopilot_deps(monkeypatch, tmp_path, mode, *, bot="grape_bot",
                          display_name="Issue Agent"):
    import src.domains.runtime.engine.service as service

    captured = {}
    monkeypatch.setattr(service, "runtime_execution_kind", lambda _id: mode)
    monkeypatch.setattr(scheduler, "_build_autopilot_prompt", lambda *a, **k: "prompt")
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.pick_engine", lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.runtime.engine.engine_select.engine_name", lambda _id: "engine-1")
    monkeypatch.setattr("src.domains.runtime.engine.instances.runtime_instance_name", lambda _id: "inst-1")
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.get_agent_workdir",
                        lambda *a, **k: str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.get_agent_display_name",
                        lambda _at: display_name)
    if bot is not None:
        monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline._resolve_bot_username_info",
                            lambda _rk: (bot, "global"))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline._validate_bot_username",
                        lambda _rk, _u: (True, "ok"))
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline._materialize_direct_workdir",
                        lambda *a, **k: "prompt")
    monkeypatch.setattr("src.kernel.prompt_builder.resolve_task_server_env",
                        lambda *a, **k: {})
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "")

    def _capture(*args, **kwargs):
        captured["env_extra"] = args[12]
        captured["agent_display_name"] = args[11]
        captured["task"] = args[1]

    monkeypatch.setattr(scheduler, "_execute_autopilot_direct", _capture)
    monkeypatch.setattr(scheduler, "_execute_autopilot_remote", _capture)
    return captured


def _run_autopilot(monkeypatch, tmp_path, mode, *, task=None, bot="grape_bot",
                   display_name="Issue Agent"):
    captured = _patch_autopilot_deps(
        monkeypatch, tmp_path, mode, bot=bot, display_name=display_name)
    scheduler._execute_autopilot_agent(
        REPO_KEY, task or {"id": 1811, "skill_name": "some-skill"}, EXEC_ID)
    return captured


@pytest.mark.parametrize("mode", ["direct", "queue_remote"])
def test_direct_and_remote_branches_inject_bot_and_agent(monkeypatch, tmp_path, mode):
    captured = _run_autopilot(monkeypatch, tmp_path, mode)

    env = captured["env_extra"]
    assert env["BOT_USERNAME"] == "grape_bot"
    assert env["AGENT_NAME"] == "Issue Agent"
    assert captured["agent_display_name"] == env["AGENT_NAME"]


def test_custom_fields_cannot_override_reserved_bot_vars(monkeypatch, tmp_path):
    task = {
        "id": 1811,
        "skill_name": "some-skill",
        "custom_fields": json.dumps([
            {"name": "BOT_USERNAME", "value": "attacker"},
            {"name": "AGENT_NAME", "value": "fake-agent"},
            {"name": "CUSTOM_FLAG", "value": "on"},
        ]),
    }
    captured = _run_autopilot(monkeypatch, tmp_path, "direct", task=task)

    env = captured["env_extra"]
    assert env["BOT_USERNAME"] == "grape_bot"
    assert env["AGENT_NAME"] == "Issue Agent"
    assert env["CUSTOM_FLAG"] == "on"


def test_repo_level_bot_username_wins(monkeypatch, tmp_path):
    import src.domains.mgmt.user.db as udb
    from src.kernel.session_manager import db, db_lock

    monkeypatch.setattr(udb, "get_global_bot_usernames", lambda: ["global_bot"])
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        db.cursor().execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, "
            "bot_username, github_webhook_token, bot_github_token) "
            "VALUES (?,'octo','issue1811','octo/issue1811',"
            "0,'','','','repo_bot','','')", (REPO_KEY,))
        db.commit()
    try:
        captured = _run_autopilot(monkeypatch, tmp_path, "direct", bot=None)
        assert captured["env_extra"]["BOT_USERNAME"] == "repo_bot"
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
            db.commit()


def test_global_bot_fallback_when_repo_level_missing(monkeypatch, tmp_path):
    import src.domains.mgmt.user.db as udb
    from src.kernel.session_manager import db, db_lock

    monkeypatch.setattr(udb, "get_global_bot_usernames_for",
                        lambda _p: ["global_bot", "other"])
    with db_lock:
        db.cursor().execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    captured = _run_autopilot(monkeypatch, tmp_path, "direct", bot=None)
    assert captured["env_extra"]["BOT_USERNAME"] == "global_bot"


def test_empty_bot_username_emits_warning(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        captured = _run_autopilot(monkeypatch, tmp_path, "direct", bot="")

    assert captured["env_extra"]["BOT_USERNAME"] == ""
    messages = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING]
    assert any(str(EXEC_ID) in m and REPOSITORY in m for m in messages), messages
