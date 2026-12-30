"""Issue #7035：技能物化落盘裁决——物化产物不得污染被跟踪的工作树。

覆盖裁决三种目标形态（受跟踪 / 未跟踪 / 工作树外）与物化后自检分支：
- 受跟踪目标 → 改道 `.grape/runtime-skills` 并登记 `info/exclude`；
- 未跟踪且未被忽略 → 同样改道（否则新增未跟踪文件即脏树）；
- 已被忽略 → 就地落盘；
- 工作树外 → 原样返回；
- 自检非空 → 只清理本次写入清单内的未跟踪产物并保持已跟踪改动可见；
- 本机/沙箱两条探测通道共用同一只读探测超时（repogit._ORIGIN_PROBE_TIMEOUT）。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from src.domains.runtime.agents.materializer.sink_cloud import CloudSandboxSink
from src.domains.runtime.agents.materializer.skill import SkillMaterializer
from src.domains.runtime.agents.materializer.skill_dir_guard import (
    RUNTIME_SKILLS_REL,
    _probe_timeout,
    local_exclude_register,
    resolve_skill_dir,
    sandbox_probe,
    verify_materialized_dir,
)

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=False,
                          env={**os.environ, **_GIT_ENV})


def _repo(tmp_path, gitignore: str = ""):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", ".")
    if gitignore:
        (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-qm", "init")
    return repo


def _status(repo):
    return [e for e in _git(repo, "status", "--porcelain").stdout.splitlines() if e.strip()]


class _Sink:
    """最小 FileSink——只提供裁决所需的 skill_dir/repo_dir 与写文件能力。"""

    def __init__(self, skill_dir, repo_dir):
        self.skill_dir = skill_dir
        self.repo_dir = repo_dir
        self.asset_dir = ""
        self.writes = []

    def write_file(self, dest_dir, rel, content):
        path = os.path.join(dest_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        self.writes.append((dest_dir, rel, content))

    def read_file(self, path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None

    def upload_skill(self, obs_url):  # pragma: no cover - 本组用例走 skill_files
        raise AssertionError("upload_skill should not be called")


class _CloudSandbox:
    """最小云沙箱——只提供裁决/自检所需的 run_cmd / skill_dir / repo_dir。"""

    def __init__(self, repo, skill_dir="", status_text=""):
        self.repo_dir = str(repo)
        self.skill_dir = skill_dir
        self.status_text = status_text
        self.calls = []

    def run_cmd(self, cmd, timeout=None):
        self.calls.append((cmd, timeout))
        if "rev-parse" in cmd:
            return (0, str(self.repo_dir))
        if "ls-files" in cmd:
            return (0, "")
        if "check-ignore" in cmd:
            return (1, "")
        if "status" in cmd:
            return (0, self.status_text)
        return (0, "")


def test_tracked_target_is_bypassed_and_excluded(tmp_path):
    repo = _repo(tmp_path, gitignore=".grape/*\n!.grape/skills/\n")
    tracked = repo / ".grape" / "skills" / "qa"
    tracked.mkdir(parents=True)
    (tracked / "SKILL.md").write_text("# qa", encoding="utf-8")
    _git(repo, "add", "-f", ".grape/skills/qa/SKILL.md")
    _git(repo, "commit", "-qm", "tracked asset")
    assert _status(repo) == []

    target = str(repo / ".grape" / "skills")
    out = resolve_skill_dir(target, repo_dir=str(repo))

    assert out == str(repo / RUNTIME_SKILLS_REL)
    exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert f"{RUNTIME_SKILLS_REL}/" in exclude
    # 物化到改道目录后工作树仍干净（已跟踪资产未被覆盖）
    os.makedirs(out, exist_ok=True)
    assert (repo / ".grape" / "skills" / "qa" / "SKILL.md").read_text(encoding="utf-8") == "# qa"
    os.makedirs(os.path.join(out, "coding"), exist_ok=True)
    with open(os.path.join(out, "coding", "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("# coding")
    assert _status(repo) == []


def test_untracked_target_is_bypassed(tmp_path):
    repo = _repo(tmp_path)  # 无 .gitignore：-.skills 既未跟踪也不会被忽略

    out = resolve_skill_dir(str(repo / ".skills"), repo_dir=str(repo))

    assert out == str(repo / RUNTIME_SKILLS_REL)


def test_ignored_target_is_used_as_is(tmp_path):
    repo = _repo(tmp_path, gitignore=".grape/*\n")

    out = resolve_skill_dir(str(repo / ".grape" / "skills"), repo_dir=str(repo))

    assert out == str(repo / ".grape" / "skills")


def test_target_outside_worktree_is_used_as_is(tmp_path):
    repo = _repo(tmp_path, gitignore=".grape/*\n")
    outside = tmp_path / "assets" / "skills"
    outside.mkdir(parents=True)

    assert resolve_skill_dir(str(outside), repo_dir=str(repo)) == str(outside)


def test_self_check_cleans_untracked_artifacts_only(tmp_path, caplog):
    repo = _repo(tmp_path)  # 无 .gitignore：物化目录既未跟踪也不会被忽略
    target = repo / ".skills"
    (target / "coding").mkdir(parents=True)
    (target / "coding" / "SKILL.md").write_text("# stray", encoding="utf-8")
    (target / "user-note.md").write_text("# not ours", encoding="utf-8")
    tracked = target / "base.md"
    tracked.write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-f", ".skills/base.md")
    _git(repo, "commit", "-qm", "init")
    tracked.write_text("x = 2\n", encoding="utf-8")  # 已跟踪改动：不得被清理

    with caplog.at_level("WARNING"):
        res = verify_materialized_dir(str(target), repo_dir=str(repo), log_tag="|t",
                                      written=["coding/SKILL.md"])

    assert res["checked"] is True and res["clean"] is False
    assert res["cleaned"] == [".skills/coding/SKILL.md"]
    assert res["dirty"] == [".skills/base.md", ".skills/user-note.md"]
    assert not (target / "coding" / "SKILL.md").exists()
    assert (target / "user-note.md").exists()  # 不在本次写入清单内 → 不删
    assert tracked.read_text(encoding="utf-8") == "x = 2\n"
    assert "self-check" in caplog.text


def test_self_check_refuses_worktree_root(tmp_path, caplog):
    repo = _repo(tmp_path)
    stray = repo / "stray.txt"
    stray.write_text("keep", encoding="utf-8")

    with caplog.at_level("WARNING"):
        res = verify_materialized_dir(str(repo), repo_dir=str(repo), written=["stray.txt"])

    assert res["skipped"] == "worktree_root"
    assert res["cleaned"] == []
    assert stray.exists()
    assert "worktree root" in caplog.text


def test_materializer_writes_bypassed_dir_and_placeholder_matches(tmp_path):
    repo = _repo(tmp_path, gitignore=".grape/skills/*\n!.grape/skills/qa/\n")
    (repo / ".grape" / "skills" / "qa").mkdir(parents=True)
    (repo / ".grape" / "skills" / "qa" / "SKILL.md").write_text("# qa", encoding="utf-8")
    _git(repo, "add", "-f", ".grape/skills/qa/SKILL.md")
    _git(repo, "commit", "-qm", "asset")

    sink = _Sink(str(repo / ".grape" / "skills"), str(repo))
    mat = SkillMaterializer(sink, env={})
    out = asyncio.run(mat.materialize(
        {"skill_files": json.dumps({"coding": {"SKILL.md": "# coding"}})},
        "dir={{SKILL_DIR}}"))

    assert sink.writes == [(str(repo / RUNTIME_SKILLS_REL), "coding/SKILL.md", "# coding")]
    assert out == f"dir={repo / RUNTIME_SKILLS_REL}"
    assert _status(repo) == []


@pytest.mark.parametrize("bad_probe", [lambda *_: (_ for _ in ()).throw(OSError("git missing"))])
def test_guard_degrades_to_target_on_probe_failure(tmp_path, bad_probe, caplog):
    """git 不可用不得阻断物化——原样返回目标。"""
    with caplog.at_level("WARNING"):
        assert resolve_skill_dir(str(tmp_path / "x"), repo_dir=str(tmp_path),
                                 probe=bad_probe) == str(tmp_path / "x")
    assert "degraded" in caplog.text


def test_workspace_excludes_keep_materialized_skills_out_of_status(tmp_path):
    """会话工作区 exclude 后：物化到 `.grape/skills/<运行时技能>` 仍可直接 rebase。"""
    from src.domains.runtime.engine.worktree_guard import ensure_workspace_git_excludes

    repo = _repo(tmp_path)
    asset = repo / ".grape" / "skills" / "qa"
    asset.mkdir(parents=True)
    (asset / "SKILL.md").write_text("# qa", encoding="utf-8")
    _git(repo, "add", "-f", ".grape/skills/qa/SKILL.md")
    _git(repo, "commit", "-qm", "asset")
    (repo / "a.txt").write_text("1\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "a")
    (repo / "b.txt").write_text("2\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-qm", "b")

    assert ensure_workspace_git_excludes(str(repo))["ok"] is True
    materialized = repo / ".grape" / "skills" / "coding"
    materialized.mkdir(parents=True)
    (materialized / "SKILL.md").write_text("# coding", encoding="utf-8")

    assert _status(repo) == []
    rebase = _git(repo, "rebase", "--exec", "true", "HEAD~1")
    assert rebase.returncode == 0, rebase.stderr
    # 已跟踪资产未被物化覆盖，且未进任何提交
    assert (asset / "SKILL.md").read_text(encoding="utf-8") == "# qa"
    assert ".grape/skills/coding" not in _git(repo, "ls-files").stdout


def test_probe_timeout_reuses_repogit_constant_both_channels(tmp_path, monkeypatch, caplog):
    """本机与沙箱两条探测通道共用同一只读探测超时（repogit._ORIGIN_PROBE_TIMEOUT）。"""
    from src.domains.runtime.engine import repogit

    assert _probe_timeout() == repogit._ORIGIN_PROBE_TIMEOUT == 15

    repo = _repo(tmp_path, gitignore=".grape/*\n!.grape/skills/\n")
    seen = {}

    def _fake_run_git(args, token="", timeout=900, **kw):
        seen["timeout"] = timeout
        return subprocess.CompletedProcess(["git"], 0, stdout=str(repo), stderr="")

    monkeypatch.setattr(repogit, "_run_git", _fake_run_git)
    # 本机通道：rev-parse 返回 repo，后续查询走同一超时值
    out = resolve_skill_dir(str(repo / ".grape" / "skills"), repo_dir=str(repo))
    assert seen["timeout"] == repogit._ORIGIN_PROBE_TIMEOUT == 15
    assert out == str(repo / RUNTIME_SKILLS_REL)

    sandbox = _CloudSandbox(repo)
    sandbox_probe(sandbox)(str(repo), ["rev-parse", "--show-toplevel"])
    assert sandbox.calls[-1][1] == repogit._ORIGIN_PROBE_TIMEOUT == 15


def test_local_probe_timeout_degrades_and_logs(tmp_path, monkeypatch, caplog):
    """本机探测超时：显式降级为原目标并记 WARNING，不静默等 900s 缺省值。"""
    from src.domains.runtime.engine import repogit

    repo = _repo(tmp_path)
    seen = {}

    def _timeout_run_git(args, token="", timeout=900, **kw):
        seen["timeout"] = timeout
        return subprocess.CompletedProcess(["git"], repogit._GIT_TIMEOUT_RETURN_CODE,
                                           stdout="", stderr="git subprocess timed out")

    monkeypatch.setattr(repogit, "_run_git", _timeout_run_git)
    target = str(repo / ".skills")
    with caplog.at_level("WARNING"):
        out = resolve_skill_dir(target, repo_dir=str(repo), log_tag="|to")
    assert seen["timeout"] == repogit._ORIGIN_PROBE_TIMEOUT
    assert out == target
    assert "timed out" in caplog.text and "degraded" in caplog.text


def test_cloud_sandbox_sink_probes_via_sandbox_and_skips_local_cleanup(tmp_path, monkeypatch):
    """云沙箱通道：裁决走沙箱 run_cmd；自检不执行本机删除（远端产物本机不可见）。"""
    from src.domains.runtime.engine import repogit

    repo = _repo(tmp_path)
    sandbox = _CloudSandbox(repo, skill_dir=str(repo / ".grape" / "skills"))
    sink = CloudSandboxSink(sandbox)
    assert sink.skill_dir == str(repo / ".grape" / "skills")  # 属性自身不再触发 run_cmd
    probe = sink.git_probe
    assert probe is not None

    out = resolve_skill_dir(sink.skill_dir, repo_dir=sink.repo_dir,
                            probe=probe, register=None, log_tag="[CloudSandboxSink]")
    assert out == str(repo / RUNTIME_SKILLS_REL)
    assert sandbox.calls and all(t == repogit._ORIGIN_PROBE_TIMEOUT for _c, t in sandbox.calls)

    # 自检：远端 probe 报未跟踪产物，但清理禁用（只报 dirty，不删本机同名文件）
    local_same = repo / RUNTIME_SKILLS_REL / "coding" / "SKILL.md"
    local_same.parent.mkdir(parents=True)
    local_same.write_text("# local", encoding="utf-8")
    sandbox.status_text = f"?? {RUNTIME_SKILLS_REL}/coding/SKILL.md\x00"
    res = verify_materialized_dir(out, repo_dir=sink.repo_dir, probe=probe,
                                  written=["coding/SKILL.md"])
    assert res["cleaned"] == []
    assert f"{RUNTIME_SKILLS_REL}/coding/SKILL.md" in res["dirty"]
    assert local_same.exists()


def test_cloud_sandbox_sink_without_run_cmd_logs_remote_not_visible(tmp_path, caplog):
    repo = _repo(tmp_path)

    class _NoRunCmd:
        repo_dir = str(repo)
        skill_dir = str(repo / ".skills")

    sink = CloudSandboxSink(_NoRunCmd())  # 沙箱无 run_cmd → git_probe 为 None
    assert sink.git_probe is None
    with caplog.at_level("WARNING"):
        res = verify_materialized_dir(sink.skill_dir, repo_dir=sink.repo_dir,
                                      probe=sink.git_probe, log_tag="|cloud")
    assert res["skipped"] == "remote_not_visible"
    assert res["checked"] is False
    assert res["clean"] is False
    assert "remote not visible" in caplog.text


def test_self_check_skips_cleanup_when_exclude_registration_missing(tmp_path, caplog):
    """登记失败（旁路目录未被忽略）时不得清理刚物化的技能树。"""
    repo = _repo(tmp_path)  # 无 .gitignore、无 info/exclude → 旁路目录不被忽略
    target = repo / RUNTIME_SKILLS_REL
    (target / "coding").mkdir(parents=True)
    skill_md = target / "coding" / "SKILL.md"
    skill_md.write_text("# coding", encoding="utf-8")

    with caplog.at_level("WARNING"):
        res = verify_materialized_dir(str(target), repo_dir=str(repo), log_tag="|reg",
                                      written=["coding/SKILL.md"])
    assert res["skipped"] == "exclude_not_registered"
    assert res["cleaned"] == []
    assert skill_md.exists()
    assert "exclude registration missing" in caplog.text


def test_local_exclude_register_reports_success_and_failure(tmp_path, monkeypatch):
    from src.domains.runtime.engine import repogit

    repo = _repo(tmp_path)
    assert local_exclude_register(str(repo), f"{RUNTIME_SKILLS_REL}/") is True
    exclude = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert f"{RUNTIME_SKILLS_REL}/" in exclude.splitlines()

    # 登记实现失效（未落盘）→ 显式返回 False
    monkeypatch.setattr(repogit, "_exclude_in_git", lambda *a, **k: None)
    assert local_exclude_register(str(repo), ".grape/other-never-written/") is False


def test_porcelain_rename_old_path_is_not_reported_as_dirty(tmp_path):
    """porcelain -z 重命名记录：紧随的旧路径 token 不得被当作独立改动。"""
    repo = _repo(tmp_path)
    skills = repo / ".skills"
    skills.mkdir()
    old = skills / "old.md"
    old.write_text("# old", encoding="utf-8")
    _git(repo, "add", "-f", ".skills/old.md")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "mv", ".skills/old.md", ".skills/new.md")

    res = verify_materialized_dir(str(skills), repo_dir=str(repo), written=[])

    assert res["dirty"] == [".skills/new.md"]
    assert ".skills/old.md" not in res["dirty"]


def test_self_check_git_status_failure_is_not_reported_clean(tmp_path, caplog):
    """git status 返回非零时自检必须报未检查（checked=False, clean=False），不得误报干净。"""
    repo = _repo(tmp_path)

    def probe(worktree, args):
        if "rev-parse" in args:
            return 0, str(repo)
        if "status" in args:
            return 128, ""
        return 0, ""

    with caplog.at_level("WARNING"):
        res = verify_materialized_dir(str(repo / ".skills"), repo_dir=str(repo),
                                      probe=probe, log_tag="|st")

    assert res["checked"] is False
    assert res["clean"] is False
    assert res["skipped"] == "status_failed"
    assert "git status failed" in caplog.text


def test_self_check_probe_exception_is_not_reported_clean(tmp_path, caplog):
    """探测抛异常时自检必须按未检查返回（clean=False, skipped=probe_error），不得假干净。"""
    repo = _repo(tmp_path)

    def probe(worktree, args):
        raise OSError("probe boom")

    with caplog.at_level("WARNING"):
        res = verify_materialized_dir(str(repo / ".skills"), repo_dir=str(repo),
                                      probe=probe, log_tag="|pe")

    assert res["checked"] is False
    assert res["clean"] is False
    assert res["skipped"] == "probe_error"
    assert "probe error" in caplog.text


def test_self_check_probe_none_is_unchecked_not_clean(tmp_path, caplog):
    """通道无探测能力（probe=None）同样是未检查，不得报 clean=True。"""
    repo = _repo(tmp_path)
    with caplog.at_level("WARNING"):
        res = verify_materialized_dir(str(repo / ".skills"), repo_dir=str(repo),
                                      probe=None, log_tag="|none")
    assert res["checked"] is False
    assert res["clean"] is False
    assert res["skipped"] == "remote_not_visible"


def test_resolve_ls_files_failure_degrades_not_assumed_untracked(tmp_path, caplog):
    """ls-files 返回非零时显式降级为原目标，不得当成「无已跟踪文件」继续裁决。"""
    repo = _repo(tmp_path, gitignore=".grape/*\n")

    def probe(worktree, args):
        if "rev-parse" in args:
            return 0, str(repo)
        if "ls-files" in args:
            return 128, ""
        return 1, ""

    target = str(repo / ".grape" / "skills")
    with caplog.at_level("WARNING"):
        out = resolve_skill_dir(target, repo_dir=str(repo), probe=probe, log_tag="|ls")

    assert out == target
    assert "degraded" in caplog.text


def test_materialize_prewarms_skill_dir_off_event_loop_without_placeholder(tmp_path):
    """仅 OBS 引用或无来源且 prompt 无 {{SKILL_DIR}} 时，git 探测仍在线程池执行。"""
    import threading

    repo = _repo(tmp_path)
    main_ident = threading.get_ident()

    def probe(worktree, args):
        assert threading.get_ident() != main_ident, "git probe ran on event loop thread"
        if "rev-parse" in args:
            return 0, str(repo)
        if "ls-files" in args:
            return 0, ""
        if "check-ignore" in args:
            return 1, ""
        if "status" in args:
            return 0, ""
        return 0, ""

    # 路径 1：无来源、prompt 无占位符
    sink = _Sink(str(repo / ".skills"), str(repo))
    sink.git_probe = probe
    mat = SkillMaterializer(sink, env={})
    out = asyncio.run(mat.materialize({}, "plain prompt"))
    assert out == "plain prompt"
    assert mat._skill_target_dir() == str(repo / RUNTIME_SKILLS_REL)

    # 路径 2：skill_files 仅含 OBS 引用、prompt 无占位符 → 走 _degrade
    sink2 = _Sink(str(repo / ".skills"), str(repo))
    sink2.git_probe = probe
    mat2 = SkillMaterializer(sink2, env={})
    out2 = asyncio.run(mat2.materialize(
        {"skill_files": json.dumps({"coding": {"__obs_key__": "obs://bucket/skill.zip"}})},
        "plain prompt"))
    assert "DEVOPS_SKILLS_DIR=" in out2
    assert "plain prompt" in out2
    assert sink2.writes and sink2.writes[0][0] == str(repo / RUNTIME_SKILLS_REL)


def test_scheduler_requeue_preflight_ready_with_bypassed_skill_dir(tmp_path, monkeypatch):
    """scheduler requeue 预检必须按裁决后的旁路目录判就绪，不得因仍查 .skills 判 not_ready。"""
    from src.domains.runtime.engine import repogit, scheduler

    ws = _repo(tmp_path)
    (ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
    bypass = ws / RUNTIME_SKILLS_REL / "sre-check"
    bypass.mkdir(parents=True)
    (bypass / "SKILL.md").write_text("# skill", encoding="utf-8")
    base = tmp_path / "codebase"
    base.mkdir()
    monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))

    res = scheduler._requeue_workspace_preflight(
        task_id="t_7035_pf", repo_key="gitcode:o/r", agent_type="sre",
        issue_id="#7035", skill="sre-check", skill_id=1, skill_files="{}",
        cwd=str(ws), env_extra="{}")

    assert res["status"] == "ready", res
    assert res["missing"] == []
    assert scheduler._skill_materialized_ready(
        str(ws / RUNTIME_SKILLS_REL), "sre-check") is True


def test_scheduler_requeue_preflight_rebuilt_workspace_uses_bypass_skill_dir(
        tmp_path, monkeypatch):
    """worktree 重建后 ws 变更：预检须用新 ws 的裁决目录判定就绪。"""
    from src.domains.runtime.engine import repogit, scheduler
    from src.domains.runtime.pipeline import event_pipeline

    base = tmp_path / "codebase"
    base.mkdir()
    old_ws = tmp_path / "issues" / "7035" / "sre"
    new_ws = tmp_path / "rebuilt" / "sre"
    monkeypatch.setattr(repogit, "repo_base_dir", lambda rk: str(base))
    monkeypatch.setattr(scheduler, "_requeue_task_token", lambda rk, tid: "")

    def _ensure(repo_key, agent_type, num, **kw):
        new_ws.mkdir(parents=True)
        _git(new_ws, "init", "-q", ".")
        (new_ws / "AGENTS.md").write_text("# repo agents", encoding="utf-8")
        return str(new_ws)

    def _materialize(ws_arg, repo_key, agent_type, skill, evt, issue_id, prompt,
                     engine_name=""):
        d = resolve_skill_dir(os.path.join(ws_arg, ".skills"), repo_dir=ws_arg)
        sk = os.path.join(d, skill)
        os.makedirs(sk, exist_ok=True)
        with open(os.path.join(sk, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("# skill")
        evt["_skill_materialize"] = {"status": "ok"}
        evt["_skill_consistency"] = {"ok": True, "source": "declared"}
        return prompt

    monkeypatch.setattr(repogit, "ensure_issue_worktree", _ensure)
    monkeypatch.setattr(event_pipeline, "_materialize_direct_workdir", _materialize)

    res = scheduler._requeue_workspace_preflight(
        task_id="t_7035_rb", repo_key="gitcode:o/r", agent_type="sre",
        issue_id="#7035", skill="sre-check", skill_id=1, skill_files="{}",
        cwd=str(old_ws), env_extra="{}")

    assert res["status"] == "rebuilt", res
    assert res["missing"] == []
    assert (new_ws / RUNTIME_SKILLS_REL / "sre-check" / "SKILL.md").is_file()


def test_policy_load_skill_egress_reads_bypassed_dir(tmp_path, monkeypatch):
    """egress 策略按 cwd 找 SKILL.md 时须经裁决读旁路目录。"""
    repo = _repo(tmp_path)
    skill_md = repo / RUNTIME_SKILLS_REL / "demo" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\negress:\n  - host: example.com\n---\nbody\n",
                        encoding="utf-8")
    monkeypatch.setenv("SANDBOX_EGRESS_ENABLED", "1")
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    import src.domains.mgmt.public as pub
    monkeypatch.setattr(pub, "get_skill_path", lambda sid: "")
    from src.domains.runtime.agents.sandbox.isolation import policy
    captured = {}

    class _FakeEngine:
        def apply(self, **kw):
            captured.update(kw)
            return "POLICY"

    monkeypatch.setattr(policy, "PolicyEngine", _FakeEngine)
    assert policy.load_skill_egress("demo", skill_id=0, cwd=str(repo)) == "POLICY"
    assert captured["skill_dir"] == str(repo / RUNTIME_SKILLS_REL / "demo")


def test_policy_load_skill_egress_logs_guard_degrade_without_silent_pass(
        tmp_path, monkeypatch, caplog):
    """裁决异常须降级回原目录并记 WARNING，不得静默吞掉。"""
    repo = _repo(tmp_path)
    skill_md = repo / ".skills" / "demo" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\negress:\n  - host: example.com\n---\nbody\n",
                        encoding="utf-8")
    monkeypatch.setenv("SANDBOX_EGRESS_ENABLED", "1")
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    import src.domains.mgmt.public as pub
    monkeypatch.setattr(pub, "get_skill_path", lambda sid: "")
    from src.domains.runtime.agents.materializer import skill_dir_guard
    from src.domains.runtime.agents.sandbox.isolation import policy
    captured = {}

    def _boom(*a, **k):
        raise RuntimeError("probe crashed")

    class _FakeEngine:
        def apply(self, **kw):
            captured.update(kw)
            return "POLICY"

    monkeypatch.setattr(skill_dir_guard, "resolve_skill_dir", _boom)
    monkeypatch.setattr(policy, "PolicyEngine", _FakeEngine)
    with caplog.at_level("WARNING"):
        assert policy.load_skill_egress("demo", skill_id=0, cwd=str(repo)) == "POLICY"
    assert captured["skill_dir"] == str(repo / ".skills" / "demo")
    assert any("skill dir guard degraded" in r.getMessage() for r in caplog.records)


def test_devbox_upload_skill_unzips_into_bypassed_dir():
    """devbox OBS 整包解压目的地须经同一裁决改道旁路目录。"""
    from src.domains.runtime.agents.sandbox.backends.devbox import DevBoxSandbox

    inst = DevBoxSandbox(issue_id="1", repo_key="gitcode:o/r", devbox_client=object())
    inst._sandbox = object()
    calls = []

    def _run_cmd(cmd, timeout=60, envs=None):
        calls.append(cmd)
        if "rev-parse" in cmd:
            return 0, "/home/devbox/repo"
        if "ls-files" in cmd:
            return 0, ""
        if "check-ignore" in cmd:
            return 1, ""
        if "status" in cmd:
            return 0, ""
        return 0, ""

    inst.run_cmd = _run_cmd
    inst.upload_skill("https://obs.test/skill.zip")
    uploads = [c for c in calls if "curl" in c]
    assert uploads, calls
    assert "unzip" in uploads[0]
    assert "/home/devbox/repo/.grape/runtime-skills" in uploads[0]
    assert "-d /home/devbox/repo/.skills " not in uploads[0]
