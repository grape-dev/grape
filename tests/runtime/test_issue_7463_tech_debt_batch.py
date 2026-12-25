"""Issue #7463：PR #3672/#3826 收敛遗留项的行为回归。

覆盖 OBS 引用单写格式必须按绑定技能名取键——多技能载荷取首个键会拉到非绑定技能包，
随后物化校验失败并把任务归为可重派；物化、重拉、requeue 预检与接管资产
（takeover._skill_assets）四个消费面共用同一取键判据。
"""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import agent
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import skill_materialize as sm

_MULTI_SKILL_FILES = {
    "sre-cli": {"__obs_key__": "skills/sre-cli/sre-cli.zip"},
    "coding-cli": {"__obs_key__": "skills/coding-cli/coding-cli.zip"},
}


def test_obs_ref_key_follows_bound_skill():
    assert agent._select_obs_ref_key(_MULTI_SKILL_FILES, "coding-cli") == \
        "skills/coding-cli/coding-cli.zip"


def test_obs_ref_key_single_entry_falls_back_without_skill():
    skill_files = {"qa-cli": {"__obs_key__": "skills/qa-cli/qa-cli.zip"}}
    assert agent._select_obs_ref_key(skill_files, "") == \
        "skills/qa-cli/qa-cli.zip"


def test_obs_ref_key_ignores_non_matching_skill():
    assert agent._select_obs_ref_key(_MULTI_SKILL_FILES, "qa-cli") == ""


def test_repull_bound_skill_consumes_bound_obs_key(tmp_path, monkeypatch):
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    sm.reset_skill_repull_window()
    fetched = []

    def _fetch_key(key, task_id=""):
        fetched.append(key)
        return None

    monkeypatch.setattr(agent, "_fetch_skill_zip_by_key", _fetch_key)
    monkeypatch.setattr(
        "src.domains.runtime.engine.transient_retry._append_task_error",
        lambda *a, **k: None)
    task = {
        "id": "t-7463-repull",
        "skill": "coding-cli",
        "skill_id": 0,
        "skill_obs_url": "",
        "skill_path": "",
        "skill_files": json.dumps(_MULTI_SKILL_FILES),
    }
    agent._repull_bound_skill(task, skill_dir, tid="t-7463-repull")
    assert fetched == ["skills/coding-cli/coding-cli.zip"]
    sm.reset_skill_repull_window()


def test_requeue_preflight_materialize_receives_bound_obs_key(tmp_path, monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline

    base = tmp_path / "codebase"
    base.mkdir()
    (base / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
    ws = tmp_path / "issues/7463/coding"
    monkeypatch.setattr(repogit, "issue_num_from", lambda s: 7463)
    monkeypatch.setattr(repogit, "is_git_agent", lambda a: True)
    monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
    monkeypatch.setattr(scheduler, "_requeue_task_token", lambda rk, tid: "")

    def _ensure(repo_key, agent_type, num, **kw):
        (ws / ".git").mkdir(parents=True)
        (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
        return str(ws)

    seen = {}

    def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                     engine_name=""):
        seen["obs_key"] = evt.get("_skill_obs_key")
        d = ws / ".skills" / skill
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text("# skill", encoding="utf-8")
        evt[sm.SKILL_CONSISTENCY_KEY] = {"ok": True}
        return prompt

    monkeypatch.setattr(repogit, "ensure_issue_worktree", _ensure)
    monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)
    res = scheduler._requeue_workspace_preflight(
        task_id="t-7463-pf", repo_key="gitcode:grape-dev/grape",
        agent_type="coding", issue_id="#7463", skill="coding-cli",
        skill_id=0, skill_files=json.dumps(_MULTI_SKILL_FILES), cwd=str(ws))
    assert res["status"] == "rebuilt"
    assert seen["obs_key"] == "skills/coding-cli/coding-cli.zip"


def test_takeover_assets_uses_bound_obs_key(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    from src.domains.runtime.engine import takeover

    requested = []

    class _Storage:
        def temporary_url(self, key, expires=300):
            requested.append(key)
            return f"https://obs.example/{key}"

        def read_file(self, key, local_path):
            return False

    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _Storage())
    warnings = []
    task = {"skill": "coding-cli", "skill_files": json.dumps(_MULTI_SKILL_FILES)}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert requested == ["skills/coding-cli/coding-cli.zip"]
    assert assets["zip_url"] == "https://obs.example/skills/coding-cli/coding-cli.zip"


def test_takeover_assets_missing_bound_skill_obs_key_warns_without_fetch(monkeypatch):
    import src.domains.runtime.storage as storage_mod
    from src.domains.runtime.engine import takeover

    requested = []

    class _Storage:
        def temporary_url(self, key, expires=300):
            requested.append(key)
            return f"https://obs.example/{key}"

        def read_file(self, key, local_path):
            return False

    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: _Storage())
    warnings = []
    task = {"skill": "qa-cli", "skill_files": json.dumps(_MULTI_SKILL_FILES)}
    assets = takeover._skill_assets(task, {"id": "u1"}, warnings)
    assert "skill_obs_unavailable" in warnings
    assert requested == []
    assert assets["zip_url"] == ""
    assert assets["files"] == {}
