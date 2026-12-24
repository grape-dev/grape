"""Issue #6692：普通关联仓与目标实现仓的 GRAPE_LINKED_WORKTREES 注入。

worker 与 direct 两条入口在建树成功后把目标实现仓与普通关联仓合并注入 env，
目标仓按目录去重、不重复出现。目标仓列表只在 `if _targets:` 分支内绑定，普通
关联仓场景 `_targets` 为空，去重推导读取未绑定变量抛 UnboundLocalError，被外层
except 吞成 WARNING，任务 env 永远缺 GRAPE_LINKED_WORKTREES。

用例覆盖：
- 两入口「只有普通关联仓」→ env 注入且与建树结果一致；
- 两入口「带 target」→ env 含目标仓一次、普通关联仓不重复；
- 两入口建树函数抛错 → 任务 errors 留 LINKED_WORKTREES_INJECT_FAILED。
摘掉入口里的 `_target_worktrees = []` / `_target_wts = []` 初始化后，普通关联仓
用例因 UnboundLocalError 变红（阴性对照）。
"""
import asyncio
import json

from test_issue_4150_local_json_shadow import _fake_modules, _FakeDB, _install_module

from src.domains.runtime.engine import agent as runtime_agent
from src.domains.runtime.engine import repogit

_LINKED = [{"repo_key": "gitcode:o/linked", "branch": "main"}]
_TARGET = [{"repo_key": "gitcode:o/target", "branch": "main", "target": True}]
_ORDINARY_WT = {"repo_key": "gitcode:o/linked", "branch": "main",
                "worktree_dir": "/tmp/wt-linked"}
_TARGET_WT = {"repo_key": "gitcode:o/target", "branch": "main",
              "worktree_dir": "/tmp/wt-target"}


def _env_worktrees(env):
    return json.loads(env["GRAPE_LINKED_WORKTREES"])


def _assert_target_once(entries, expected):
    assert entries == expected, entries
    assert sum(1 for e in entries if e == expected[0]) == 1, entries


# ---------------------------------------------------------------- direct 入口


def _run_direct(monkeypatch, tmp_path, *, linked_repos, target_repos,
                wt_list, target_wts, agent_type="coding", wt_raises=False):
    captured = {}
    fakes = _fake_modules(
        tmp_path, captured, linked_repos=linked_repos, task_errors=(),
        done_event=("done", {"exit_code": 0, "text": "", "errors": []}))
    rg = fakes["src.domains.runtime.engine.repogit"]
    rg.target_linked_repos_from_env.return_value = list(target_repos)
    rg.target_repo_writable_block.return_value = (None, list(target_wts))
    if wt_raises:
        rg.ensure_linked_repo_worktrees.side_effect = RuntimeError("linked boom")
    else:
        rg.ensure_linked_repo_worktrees.return_value = list(wt_list)
    rg.linked_worktrees_env_value.side_effect = repogit.linked_worktrees_env_value
    for name, fake in fakes.items():
        _install_module(monkeypatch, name, fake)

    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", _FakeDB(), raising=False)
    import threading
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=False)
    from unittest import mock
    monkeypatch.setattr(sm, "add_message", mock.MagicMock(), raising=False)

    from src.domains.runtime.engine.direct_executor import _execute_agent_inner
    evt = {"repository": "test/repo", "issue_id": "#6692", "type": "issue", "payload": {}}
    _execute_agent_inner("github:test/repo", 6692001, agent_type, "hermes",
                         "coding-cli", evt, runtime_id=0, task_id="t_6692_direct")
    return captured["env_extra"], fakes


def test_direct_entry_injects_linked_worktrees_for_ordinary_repos(monkeypatch, tmp_path):
    env, _ = _run_direct(monkeypatch, tmp_path, linked_repos=_LINKED,
                         target_repos=[], wt_list=[_ORDINARY_WT], target_wts=[])
    assert _env_worktrees(env) == [
        {"repo_key": "gitcode:o/linked", "branch": "main", "dir": "/tmp/wt-linked"}]


def test_direct_entry_injects_target_once_alongside_linked(monkeypatch, tmp_path):
    env, _ = _run_direct(monkeypatch, tmp_path, linked_repos=_LINKED + _TARGET,
                         target_repos=_TARGET, wt_list=[_ORDINARY_WT, _TARGET_WT],
                         target_wts=[_TARGET_WT])
    _assert_target_once(_env_worktrees(env), [
        {"repo_key": "gitcode:o/target", "branch": "main", "dir": "/tmp/wt-target"},
        {"repo_key": "gitcode:o/linked", "branch": "main", "dir": "/tmp/wt-linked"},
    ])


def test_direct_entry_records_inject_failure(monkeypatch, tmp_path):
    _, fakes = _run_direct(monkeypatch, tmp_path, linked_repos=_LINKED,
                           target_repos=[], wt_list=[], target_wts=[], wt_raises=True)
    rec = fakes["src.domains.runtime.engine.transient_retry"].record_linked_worktrees_inject_failed
    assert rec.called, "建树失败未留任务 errors"
    task_id, repo_key, agent_type, reason = rec.call_args[0]
    assert task_id == "t_6692_direct"
    assert "linked boom" in str(reason)


# ---------------------------------------------------------------- worker 入口


class _Client:
    async def task_start(self, tid):
        pass

    async def report_messages(self, tid, batch):
        return True

    async def complete(self, *a, **k):
        pass

    async def fail(self, *a, **k):
        pass


def _run_worker(monkeypatch, tmp_path, *, linked_repos, target_repos,
                wt_list, target_wts, wt_raises=False, errors=None):
    task = {
        "id": "t_6692_worker",
        "cwd": str(tmp_path / "issues" / "6692" / "coding"),
        "prompt": "p",
        "runtime_session_id": "",
        "event_type": "issue_opened",
        "account": "o/r",
        "user_id": 0,
        "repo_gitcode_token": "tok",
        "repo_key": "gitcode:o/r",
        "issue_id": "#6692",
        "issue_session_id": "sess-6692",
        "agent_type": "coding",
        "env_extra": {
            "GRAPE_LINKED_REPOS": json.dumps(linked_repos, ensure_ascii=False),
            "GRAPE_SERVER_URL": "http://localhost:8080",
            "BOT_USERNAME": "test-bot",
            "BOT_EMAIL": "test-bot@example.com",
            "GIT_COMMIT_USERNAME": "test-bot",
            "GIT_COMMIT_EMAIL": "test-bot@example.com",
        },
        "skill_files": "{}",
        "project_info_files": "{}",
        "server_url": "http://localhost:8080",
    }
    monkeypatch.setattr(repogit, "target_linked_repos_from_env",
                        lambda env=None: list(target_repos))
    monkeypatch.setattr(repogit, "target_repo_writable_block",
                        lambda *a, **k: (None, list(target_wts)))
    if wt_raises:
        def _raise(*a, **k):
            raise RuntimeError("linked boom")
        monkeypatch.setattr(repogit, "ensure_linked_repo_worktrees", _raise)
    else:
        monkeypatch.setattr(repogit, "ensure_linked_repo_worktrees",
                            lambda *a, **k: list(wt_list))
    monkeypatch.setattr(repogit, "repo_session_mismatch_block", lambda *a, **k: None)
    monkeypatch.setattr(repogit, "ensure_issue_worktree",
                        lambda *a, **k: str(tmp_path / "wt-main"))
    if errors is not None:
        from src.domains.runtime.engine import transient_retry as _tr
        monkeypatch.setattr(_tr, "_append_task_error",
                            lambda tid, rec: errors.append((tid, rec)), raising=False)

    captured = {}

    def _stream(*a, **kw):
        captured["env"] = dict(kw.get("env_extra") or {})
        yield ("done", {"exit_code": 0, "text": "done", "oc_session_id": ""})

    monkeypatch.setattr("src.domains.runtime.engine.executor.stream_runtime", _stream)
    asyncio.run(runtime_agent._execute_task(_Client(), task))
    return captured["env"]


def test_worker_entry_injects_linked_worktrees_for_ordinary_repos(monkeypatch, tmp_path):
    env = _run_worker(monkeypatch, tmp_path, linked_repos=_LINKED,
                      target_repos=[], wt_list=[_ORDINARY_WT], target_wts=[])
    assert _env_worktrees(env) == [
        {"repo_key": "gitcode:o/linked", "branch": "main", "dir": "/tmp/wt-linked"}]


def test_worker_entry_injects_target_once_alongside_linked(monkeypatch, tmp_path):
    env = _run_worker(monkeypatch, tmp_path, linked_repos=_LINKED + _TARGET,
                      target_repos=_TARGET, wt_list=[_ORDINARY_WT, _TARGET_WT],
                      target_wts=[_TARGET_WT])
    _assert_target_once(_env_worktrees(env), [
        {"repo_key": "gitcode:o/target", "branch": "main", "dir": "/tmp/wt-target"},
        {"repo_key": "gitcode:o/linked", "branch": "main", "dir": "/tmp/wt-linked"},
    ])


def test_worker_entry_records_inject_failure(monkeypatch, tmp_path):
    errors = []
    _run_worker(monkeypatch, tmp_path, linked_repos=_LINKED, target_repos=[],
                wt_list=[], target_wts=[], wt_raises=True, errors=errors)
    assert errors, "建树失败未留任务 errors"
    task_id, record = errors[0]
    assert task_id == "t_6692_worker"
    assert record["error_code"] == "LINKED_WORKTREES_INJECT_FAILED"
    assert record["agent_type"] == "coding"
    assert record["issue_number"] == "#6692"
    assert "linked boom" in record["reason"]