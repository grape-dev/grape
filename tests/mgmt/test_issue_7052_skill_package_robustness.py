# -*- coding: utf-8 -*-
"""Issue #7052：技能包物化/分发链路健壮性。

覆盖：缺引用 references 的包 fail-closed 且不留残留、补齐后重试成功、
SKILL.md 不可读不再按「引用齐全」放行、__obs_key__ 等契约元数据键不落盘、
失败/重试路径清理临时目录与空壳目录、派发未解析不再静默回落 skill_id=0、
派发前 grape CLI 存在性与版本核对。
"""
from __future__ import annotations

import builtins
import os

import pytest

from src.domains.mgmt.user import db as user_db
from src.domains.runtime.engine import dependency_check
from src.domains.runtime.engine import skill_materialize as sm


SKILL_MD = """---
name: demo-skill
---
# Demo Skill

Read references/runbook.md before use.
"""


def _mk_files(with_refs=True):
    files = {"SKILL.md": SKILL_MD}
    if with_refs:
        files["references/runbook.md"] = "# runbook"
    return files


@pytest.fixture
def skills_root(tmp_path):
    d = tmp_path / ".skills"
    d.mkdir()
    return str(d)


def _entries(root):
    return sorted(os.listdir(root))


# ── ① 完整性校验 fail-closed + 不留半成品 ──────────────────

def test_missing_reference_fails_closed_without_residue(skills_root):
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files(False))
    assert not ok
    assert "references/runbook.md" in reason
    # 失败不写半成品目录，也不留临时目录
    assert _entries(skills_root) == []


def test_retry_after_reference_fixed_succeeds(skills_root):
    ok, _ = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files(False))
    assert not ok
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok, reason
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "references/runbook.md"))


def test_unreadable_skill_md_is_not_treated_as_complete(skills_root, monkeypatch):
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok, reason
    skill_dir = os.path.join(skills_root, "demo-skill")

    real_open = builtins.open

    def _deny(path, *a, **k):
        if str(path).endswith(os.path.join("demo-skill", "SKILL.md")):
            raise PermissionError("permission denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr(builtins, "open", _deny)
    ok, missing, _extra, _vd = sm.validate_skill_dir(skill_dir, ["SKILL.md", "references/runbook.md"])
    assert not ok
    assert any(m == "SKILL.md:unreadable" for m in missing)


def test_whitespace_only_skill_md_is_incomplete_on_both_paths(skills_root):
    # 空白正文在引擎侧与云侧必须是同一结论：都不当作可用技能。
    files = {"SKILL.md": "  \n\t\n"}
    ok, missing = sm.validate_skill_files(files)
    assert not ok and missing == ["SKILL.md"]

    skill_dir = os.path.join(skills_root, "blank-skill")
    os.makedirs(skill_dir)
    with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("  \n\t\n")
    ok, missing, _extra, _vd = sm.validate_skill_dir(skill_dir)
    assert not ok
    assert "SKILL.md:unreadable" in missing


# ── ③ 残留清理（__obs_key__ / 空壳 / 临时目录） ────────────

def test_obs_key_metadata_is_not_written_as_file(skills_root):
    files = _mk_files()
    files["__obs_key__"] = "obs/skills/demo-skill.zip"
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", files)
    assert ok, reason
    assert not os.path.exists(os.path.join(skills_root, "demo-skill", "__obs_key__"))


def test_package_init_file_is_not_dropped_as_metadata(skills_root):
    # 双下划线前缀的包内真实文件必须落盘，不被「近似元数据键」剔除（Issue #7052 F4）。
    files = _mk_files()
    files["scripts/__init__.py"] = ""
    files["__obs_key__"] = "obs/skills/demo-skill.zip"
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", files)
    assert ok, reason
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "scripts/__init__.py"))
    assert not os.path.exists(os.path.join(skills_root, "demo-skill", "__obs_key__"))


def test_metadata_only_skill_files_is_empty_package(skills_root):
    ok, reason = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", {"__obs_key__": "obs/skills/demo-skill.zip"})
    assert not ok
    assert "empty skill_files" in reason
    assert _entries(skills_root) == []


def test_retry_replaces_empty_shell_and_keeps_concurrent_tmp(skills_root):
    # 空壳目标目录被本次物化替换；但同技能的其它临时目录可能属于并行任务，
    # 清理只删本次实例，不得按 skill 名前缀误删（Issue #7052 F6）。
    os.makedirs(os.path.join(skills_root, "demo-skill"))
    concurrent_tmp = os.path.join(skills_root, ".tmp-demo-skill-live")
    os.makedirs(concurrent_tmp)
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok, reason
    assert os.path.isdir(concurrent_tmp)
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "SKILL.md"))


def test_zip_failure_only_removes_own_tmp(skills_root):
    # 另一个进行中的 zip 物化临时目录不被本次失败清理误删（Issue #7052 F6）。
    other = os.path.join(skills_root, ".tmp-zip-other-instance")
    os.makedirs(other)
    ok, installed, _reason = sm.materialize_skill_zip_atomic(skills_root, b"not-a-zip")
    assert not ok
    assert installed == []
    assert os.path.isdir(other)


def test_empty_files_retry_prunes_previous_empty_shell(skills_root):
    os.makedirs(os.path.join(skills_root, "demo-skill"))
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", {"__obs_key__": "x"})
    assert not ok
    assert "empty skill_files" in reason
    assert not os.path.isdir(os.path.join(skills_root, "demo-skill"))


def test_prune_keeps_valid_and_fallback_dirs(skills_root):
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok, reason
    assert sm.write_skill_fallback(skills_root, "notice-skill", reason="boom", stage="zip")
    empty_shell = os.path.join(skills_root, "shell-skill")
    os.makedirs(empty_shell)

    removed = sm.prune_skill_residue(skills_root, "shell-skill")

    assert removed == [empty_shell]
    assert not os.path.isdir(empty_shell)
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "SKILL.md"))
    assert os.path.isfile(os.path.join(skills_root, "notice-skill", sm.FALLBACK_FILENAME))


def test_prune_other_skill_tmp_is_left_alone(skills_root):
    other_tmp = os.path.join(skills_root, ".tmp-other-skill-live")
    os.makedirs(other_tmp)

    sm.prune_skill_residue(skills_root, "demo-skill",
                           tmp_prefix=f"{sm.TMP_PREFIX}-demo-skill-")

    assert os.path.isdir(other_tmp)


# ── ② 派发未解析可见 ─────────────────────────────────────

def test_unresolved_dispatch_reports_reason(monkeypatch, caplog):
    monkeypatch.setattr(user_db, "resolve_skill_id", lambda *a, **k: 0)
    monkeypatch.setattr(user_db, "get_skill_by_id", lambda *a, **k: None)
    with caplog.at_level("WARNING"):
        res = user_db.resolve_skill_dispatch(
            "ghost-skill", 0, repo_key="gitcode:org/repo", scene_id="scene-x",
            node_tag="coding", agent_type="coding")

    assert res["skill_id"] == 0
    assert res["skill_source"] == "unresolved"
    assert res["degraded"] is True
    assert "ghost-skill" in res["degrade_reason"]
    assert any("unresolved skill" in r.getMessage() for r in caplog.records)


# ── ④ grape CLI 存在性与版本核对 ─────────────────────────

def _task(**kw):
    task = {
        "id": "t_7052",
        "agent_type": "coding",
        "prompt": "do work",
        "skill": "device-coding",
        "repo_key": "gitcode:org/repo",
        "issue_id": "#7052",
        "issue_session_id": "s1",
        "cwd": "",
    }
    task.update(kw)
    return task


@pytest.fixture
def _quiet_token_probe(monkeypatch):
    monkeypatch.setattr(
        "src.kernel.token_service.resolve_repo_config_level",
        lambda rk: type("L", (), {"level": "repo"})())


def test_missing_grape_cli_warns_without_blocking(monkeypatch, _quiet_token_probe, caplog):
    # 缺 CLI 不再 fail-closed：agent 可按 skill 指导自行下载/安装 grape CLI，只告警留痕。
    monkeypatch.delenv("GRAPE_CLI_BIN", raising=False)
    monkeypatch.setattr("shutil.which", lambda *a, **k: None)

    with caplog.at_level("WARNING"):
        dependency_check.validate_task_dependencies(_task(), "opencode")

    msgs = [r.getMessage() for r in caplog.records]
    assert any("grape" in m and "not found" in m for m in msgs), msgs
    assert any("runtime CLI dependency missing" in m for m in msgs), msgs


def test_grape_cli_name_form_is_resolved_via_path(monkeypatch):
    # GRAPE_CLI_BIN=grape 是名字形态，必须走 PATH 解析，不能按路径 isfile 判缺失（F2）。
    monkeypatch.setenv("GRAPE_CLI_BIN", "grape")
    monkeypatch.setattr("shutil.which", lambda *a, **k: "/opt/grape/.venv/bin/grape")
    monkeypatch.setattr("src.domains.runtime.engine.cli_version_guard.probe_cli_version",
                        lambda *a, **k: "0.3.4")

    result = dependency_check.probe_cli_dependency()

    assert result["status"] == "ok", result
    assert result["binary"] == "/opt/grape/.venv/bin/grape"


def test_grape_cli_path_form_missing_when_absent(monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_BIN", "/nonexistent/grape")
    monkeypatch.setattr("shutil.which", lambda *a, **k: None)

    result = dependency_check.probe_cli_dependency()

    assert result["status"] == "missing"


def test_unknown_cli_version_warns_without_blocking(monkeypatch, _quiet_token_probe, caplog, tmp_path):
    binary = tmp_path / "grape"
    binary.write_text("")
    binary.chmod(0o755)
    monkeypatch.setenv("GRAPE_CLI_BIN", str(binary))
    monkeypatch.setattr("src.domains.runtime.engine.cli_version_guard.probe_cli_version",
                        lambda *a, **k: "")

    with caplog.at_level("WARNING"):
        dependency_check.validate_task_dependencies(_task(), "opencode")

    assert any("version unverifiable" in r.getMessage() for r in caplog.records)


def test_chat_role_also_warns_on_missing_grape_cli(monkeypatch, _quiet_token_probe, caplog):
    # chat 与其它 CLI 角色同口径：缺 CLI 同样告警留痕，但不阻断（F3）。
    monkeypatch.delenv("GRAPE_CLI_BIN", raising=False)
    monkeypatch.setattr("shutil.which", lambda *a, **k: None)

    with caplog.at_level("WARNING"):
        dependency_check.validate_task_dependencies(
            _task(agent_type="chat", skill="", prompt="reply"), "opencode")

    assert any("'grape' not found for chat" in r.getMessage() for r in caplog.records)


def test_stale_grape_cli_only_warns(monkeypatch, _quiet_token_probe, caplog):
    monkeypatch.delenv("GRAPE_CLI_BIN", raising=False)
    monkeypatch.setattr("shutil.which", lambda *a, **k: "/usr/local/bin/grape")
    monkeypatch.setattr("src.domains.runtime.engine.cli_version_guard.probe_cli_version",
                        lambda *a, **k: "0.0.1")
    monkeypatch.setattr("src.kernel.cli_version.GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION",
                        "9.9.9", raising=False)
    monkeypatch.setenv("GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION", "9.9.9")

    with caplog.at_level("WARNING"):
        dependency_check.validate_task_dependencies(_task(), "opencode")

    assert any("below intercept floor" in r.getMessage() for r in caplog.records)


def test_sandbox_cli_probe_reuses_endpoint_timeout_and_version_gate(monkeypatch):
    # 沙箱探测与端侧同口径（B2/A8）：超时用具名常量，版本低于拦截线判 stale。
    from src.domains.runtime.engine import cloud_worker

    seen = {}

    class _Sandbox:
        def run_cmd(self, cmd, timeout=60):
            seen["timeout"] = timeout
            return 0, "FOUND:/usr/local/bin/grape\n0.0.1"

    monkeypatch.setenv("GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION", "9.9.9")

    result = cloud_worker.probe_sandbox_cli(_Sandbox())

    assert seen["timeout"] == cloud_worker._SANDBOX_CLI_PROBE_TIMEOUT_S == 5.0
    assert result["status"] == "stale", result
    assert result["floor"] == "9.9.9"


def test_sandbox_cli_probe_unparsable_version_is_unknown(monkeypatch):
    from src.domains.runtime.engine import cloud_worker

    class _Sandbox:
        def run_cmd(self, cmd, timeout=60):
            return 0, "FOUND:/usr/local/bin/grape\n"

    result = cloud_worker.probe_sandbox_cli(_Sandbox())

    assert result["status"] == "unknown", result

# ── ⑤ 云沙箱物化与端侧同口径（F1） ─────────────────────────

class _FakeSink:
    def __init__(self):
        self.skill_dir = "/fake/skills"
        self.written = {}

    def write_file(self, dest_dir, rel, content):
        self.written[f"{dest_dir}/{rel}"] = content


def _cloud_materialize(files):
    import asyncio
    from src.domains.runtime.agents.materializer.skill import (
        SkillMaterializer, SkillMaterializeError,
    )
    sink = _FakeSink()
    m = SkillMaterializer(sink, env={})
    task = {"skill_files": __import__("json").dumps({"demo-skill": files})}
    return asyncio.run(m.materialize(task, "{{SKILL_DIR}}")), sink, SkillMaterializeError


def test_cloud_materialize_fails_closed_on_missing_reference():
    # 缺 references/runbook.md → 写沙箱前失败，不落任何文件（不半成品伪成功）。
    from src.domains.runtime.agents.materializer.skill import (
        SkillMaterializer, SkillMaterializeError,
    )
    import asyncio, json
    sink = _FakeSink()
    with pytest.raises(SkillMaterializeError):
        asyncio.run(SkillMaterializer(sink, env={}).materialize(
            {"skill_files": json.dumps({"demo-skill": {"SKILL.md": SKILL_MD}})}, ""))
    assert sink.written == {}


def test_cloud_materialize_drops_obs_key_and_keeps_init():
    files = _mk_files()
    files["__obs_key__"] = "obs/skills/demo-skill.zip"
    files["scripts/__init__.py"] = ""
    prompt, sink, _err = _cloud_materialize(files)
    written = {k.split("/demo-skill/", 1)[1] for k in sink.written}
    assert "SKILL.md" in written
    assert "references/runbook.md" in written
    assert "scripts/__init__.py" in written
    assert "__obs_key__" not in written
    assert prompt == "/fake/skills"


def test_cloud_execute_task_missing_cli_logs_and_continues(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from src.domains.runtime.engine import cloud_worker as cw

    class _Client:
        def __init__(self):
            self.messages = []

        async def report_messages(self, tid, msgs):
            self.messages.extend(msgs)
            return True

        async def fail(self, *a, **k):
            return None

        async def report_sandbox_status(self, *a, **k):
            return None

        async def report_progress(self, *a, **k):
            return None

        async def get_task_state(self, *a, **k):
            return "running"

        async def requeue(self, *a, **k):
            return {"recycled": False}

        async def get_provider_active_sandboxes(self, *a, **k):
            return {}

    class _Sandbox:
        _sandbox_id = ""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def kill(self):
            return True

        def run_cmd(self, *a, **k):
            return 0, ""

    class _Materializer:
        def __init__(self, **kw):
            pass

        async def materialize(self, task, prompt):
            return prompt

    class _UsageReporter:
        def __init__(self, *a, **k):
            pass

        async def feed_and_report(self, *a, **k):
            return None

        async def export_ledgers(self, *a, **k):
            return None

        async def drain(self, *a, **k):
            return None

    class _Services:
        async def revoke_proxy_token(self, *a, **k):
            return None

    async def _fake_env(client, tid, _log, extras=None):
        return {}, 1, []

    async def _fake_repo_state(sandbox):
        return "unknown"

    async def _fake_probe_egress(sandbox, env):
        return True, "", env.get("GRAPE_SERVER_URL", "")

    async def _fake_dispatch(*a, **k):
        yield "done", {"ok": True}

    client = _Client()
    monkeypatch.setattr(cw, "_get_task_env_with_retry", _fake_env)
    monkeypatch.setattr(cw, "_degrade_delivery_head_check_for_no_worktree", lambda *a, **k: None)
    monkeypatch.setattr(cw, "_sandbox_server_candidates", lambda *a, **k: [])
    monkeypatch.setattr(cw, "_probe_sandbox_egress", _fake_probe_egress)
    monkeypatch.setattr(cw, "_cloud_repo_state", _fake_repo_state)
    monkeypatch.setattr(cw, "probe_sandbox_cli", lambda sandbox: {"status": "missing"})
    monkeypatch.setattr(cw, "_CloudUsageReporter", _UsageReporter)
    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.sandbox_context.build_context",
        lambda task: SimpleNamespace(
            provider_id=0, sandbox_provider="", template_id="", repo_url="",
            bot_token="", work_branch="dev", clone_username="",
            clone_identity_error="", engine_type="", repo_key="gitcode:org/repo"))
    monkeypatch.setattr(
        "src.domains.runtime.agents.sandbox.sandbox_manager.prepare",
        lambda **kw: _Sandbox())
    monkeypatch.setattr(
        "src.domains.runtime.engine.worker_services.create_worker_services",
        lambda **kw: _Services())
    monkeypatch.setattr(
        "src.domains.runtime.agents.materializer.DefaultMaterializer",
        _Materializer)
    monkeypatch.setattr(
        "src.domains.runtime.agents.materializer.CloudSandboxSink",
        lambda sandbox: object())
    monkeypatch.setattr(
        "src.domains.runtime.engine.agent.backend_for_engine",
        lambda name: "opencode")
    monkeypatch.setattr(
        "src.domains.runtime.agents.executor.get_backend",
        lambda name: object())
    monkeypatch.setattr(
        "src.domains.runtime.agents.executor.dispatch_execution_async",
        _fake_dispatch)
    monkeypatch.setattr(
        "src.domains.runtime.engine.checkpoint.record_activity",
        lambda *a, **k: None)

    task = {
        "id": "t_7930",
        "agent_type": "coding",
        "event_type": "devops",
        "repo_key": "gitcode:org/repo",
        "issue_id": "#7930",
        "prompt": "do work",
        "server_url": "http://example.test",
        "repo_gitcode_token": "test-token",
    }
    result = asyncio.run(cw._cloud_execute_task(client, task, "opencode"))

    logs = [m.get("data", "") for m in client.messages if m.get("type") == "log"]
    assert any("cli_dependency_missing" in line for line in logs), logs
    assert "_error" not in result, result
    assert result.get("ok") is True, result
