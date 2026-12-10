"""Issue #6471：跨仓实现任务按目标仓物化 worktree / 签发凭据作用域。

覆盖两条根因：
- 场景声明目标实现仓后，并入 linked_repos 的条目必须带 ``target: True``，
  worker/direct 的开工前置才认它为「要物化 worktree 并按仓取凭据」的目标仓；
- 场景目标仓必须进入换券授权面，否则跨仓任务换券恒 403「仓库作用域不匹配」。
"""
from __future__ import annotations

import json

HOST = "gitcode:GTDTeam/GTD-Portal"
TARGET = "gitcode:GTDTeam/GTD-Backend"


def test_scene_target_repo_is_marked_target_for_worktree_preflight(monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline as ep

    monkeypatch.setattr(ep, "_read_scene_linked_repos",
                        lambda repo_key, issue_id="": [])
    monkeypatch.setattr(ep, "_issue_implementation_repo",
                        lambda repo_key, issue_id: {})
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr("src.api.session_store.get_scene_advanced_options",
                        lambda repo_key, scene_id: {"target_repo": TARGET + ":zhujinting"})

    linked = ep._task_linked_repos(HOST, "#281", {})

    entry = [x for x in linked if x.get("repo_key") == TARGET]
    assert entry and entry[0].get("target") is True
    assert entry[0].get("branch") == "zhujinting"
    # 与开工前置同一判据：带 target 标记的目标仓才会被物化 worktree 并取凭据。
    assert repogit.target_linked_repos_from_env(
        {"GRAPE_LINKED_REPOS": json.dumps(linked, ensure_ascii=False)}) == entry


def test_no_target_declaration_keeps_host_only(monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline as ep

    monkeypatch.setattr(ep, "_read_scene_linked_repos",
                        lambda repo_key, issue_id="": [])
    monkeypatch.setattr(ep, "_issue_implementation_repo",
                        lambda repo_key, issue_id: {})
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr("src.api.session_store.get_scene_advanced_options",
                        lambda repo_key, scene_id: {})

    linked = ep._task_linked_repos(HOST, "#281", {})
    assert not repogit.target_linked_repos_from_env(
        {"GRAPE_LINKED_REPOS": json.dumps(linked, ensure_ascii=False)})


def test_credential_scope_includes_scene_target_repo(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt
    from src.domains.mgmt.routes import repos

    monkeypatch.setattr(rt, "task_issue_repo", lambda task_id: ("#281", HOST))
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr(mgmt_public, "scene_linked_repos_any",
                        lambda scene_id, repo_key: ("", json.dumps({})))
    monkeypatch.setattr("src.api.session_store.get_scene_advanced_options",
                        lambda repo_key, scene_id: {"target_repo": TARGET})

    keys = repos._session_scene_linked_repo_keys(
        {"repo_key": HOST, "session_key": "task-1"})
    assert TARGET in keys

def test_credential_scope_includes_issue_own_repo_when_session_differs(monkeypatch):
    """Issue 实际归属仓 ≠ 会话注入仓时，归属仓也应可换券（不再只能只读）。"""
    import src.domains.runtime.public as rt
    from src.domains.mgmt.routes import repos

    monkeypatch.setattr(rt, "task_issue_repo", lambda task_id: ("#281", TARGET))
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "")

    keys = repos._session_scene_linked_repo_keys(
        {"repo_key": HOST, "session_key": "task-1"})
    assert TARGET in keys


def _isolate_build_task_env(monkeypatch, target_opts):
    """隔离 build_task_env 的数据库/外部依赖，仅暴露场景目标仓注入契约。"""
    from src.domains.runtime.pipeline import event_pipeline as ep

    monkeypatch.setattr(ep, "_read_scene_linked_repos",
                        lambda repo_key, issue_id="": [])
    monkeypatch.setattr(ep, "_issue_implementation_repo",
                        lambda repo_key, issue_id: {})
    monkeypatch.setattr(ep, "_issue_implementation_repo_from_evt", lambda evt: {})
    monkeypatch.setattr("src.domains.runtime.engine.repogit._read_scene_work_branch",
                        lambda repo_key, issue_id="": "")
    monkeypatch.setattr(ep, "_resolve_account_chain",
                        lambda *a, **k: "")
    monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_linked_repo_tokens", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_task_python_env", lambda *a, **k: None)
    monkeypatch.setattr("src.kernel.prompt_builder.resolve_task_server_env",
                        lambda runtime_id: {})
    monkeypatch.setattr("src.api.session_store.resolve_scene_id",
                        lambda repo_key, issue_id="": "scene-1")
    monkeypatch.setattr("src.api.session_store.get_scene_advanced_options",
                        lambda repo_key, scene_id: target_opts)


def test_build_task_env_redispatch_injects_target_repo_for_coding(monkeypatch):
    """重派/对话入队经 build_task_env：coding 任务必须带上目标仓 env 与 target 标记。"""
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.pipeline import event_pipeline as ep

    _isolate_build_task_env(monkeypatch, {"target_repo": TARGET + ":zhujinting"})

    env = ep.build_task_env(HOST, "coding", "#281")

    assert env.get("GRAPE_TARGET_REPO") == TARGET
    assert env.get("GRAPE_TARGET_REPO_BRANCH") == "zhujinting"
    assert env.get("GRAPE_TARGET_REPO_FULL_NAME") == "GTDTeam/GTD-Backend"
    # 与开工前置同一判据：下发的 linked_repos 含带 target 标记的目标仓。
    entry = repogit.target_linked_repos_from_env(
        {"GRAPE_LINKED_REPOS": env.get("GRAPE_LINKED_REPOS", "[]")})
    assert entry and entry[0].get("repo_key") == TARGET
    assert entry[0].get("target") is True


def test_build_task_env_non_coding_skips_target_env(monkeypatch):
    """非 coding agent 仅并入 linked_repos，不注入 GRAPE_TARGET_REPO*（coding-only 契约）。"""
    from src.domains.runtime.pipeline import event_pipeline as ep

    _isolate_build_task_env(monkeypatch, {"target_repo": TARGET})

    env = ep.build_task_env(HOST, "qa", "#281")

    assert "GRAPE_TARGET_REPO" not in env
    assert "GRAPE_TARGET_REPO_BRANCH" not in env
    assert "GRAPE_TARGET_REPO_FULL_NAME" not in env
