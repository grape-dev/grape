# -*- coding: utf-8 -*-
import asyncio
import json
import os

from src.domains.runtime.agents.materializer.skill import SkillMaterializer
from src.domains.runtime.engine import skill_materialize as sm


class _ReadbackSink:
    def __init__(self, *, asset_dir="/home/user/.grape-assets", upload_entries=None,
                 truncate_entry=False):
        self.asset_dir = asset_dir
        self.skill_dir = ""
        self.repo_dir = ""
        self._files = {}
        self._upload_entries = list(upload_entries or [])
        self._truncate_entry = truncate_entry
        self.uploads = 0

    def write_file(self, dest_dir, rel, content):
        path = f"{dest_dir}/{rel}"
        if self._truncate_entry and rel.endswith("SKILL.md"):
            content = ""
            self._truncate_entry = False
        self._files[path] = content

    def upload_skill(self, obs_url):
        self.uploads += 1
        entry = self._upload_entries.pop(0) if self._upload_entries else ""
        base = f"{self.asset_dir}/skills/vod-cli"
        self._files[f"{base}/SKILL.md"] = entry
        self._files[f"{base}/references/a.md"] = "# a"

    def read_file(self, path):
        if path not in self._files:
            raise FileNotFoundError(path)
        return self._files[path]


class _NoReadSink:
    def __init__(self, asset_dir="/home/user/.grape-assets"):
        self.asset_dir = asset_dir
        self.skill_dir = ""
        self.repo_dir = ""
        self._files = {}

    def write_file(self, dest_dir, rel, content):
        self._files[f"{dest_dir}/{rel}"] = content

    def upload_skill(self, obs_url):
        raise RuntimeError("unexpected upload")


def _run(mat, task, prompt="dir={{SKILL_DIR}}"):
    return asyncio.run(mat.materialize(task, prompt))


async def _progress(calls, stage, detail):
    calls.append((stage, detail))


def _registry_skill(tmp_path, content="# vod-cli\n\nsee references/a.md"):
    d = tmp_path / "registry" / "vod-cli"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(content, encoding="utf-8")
    (d / "references").mkdir()
    (d / "references" / "a.md").write_text("# a", encoding="utf-8")
    return d


def test_empty_entry_after_obs_upload_degrades_with_bound_skill_id(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    sink = _ReadbackSink(upload_entries=[""])
    progress_calls = []
    mat = SkillMaterializer(sink, env={"SKILL_OBS_URL": "https://obs/a.zip"},
                            progress=lambda s, d="": _progress(progress_calls, s, d))
    task = {"skill": "vod-cli", "skill_id": 2753}

    out = _run(mat, task)

    assert sink.uploads == 1
    assert task["_skill_materialize"]["status"] == "degraded"
    assert task["_skill_materialize"]["skill_id"] == 2753
    assert "SKILL.md" in task["_skill_materialize"]["detail"]
    assert any(path.endswith("vod-cli/FALLBACK.md") for path in sink._files)
    assert "[Skill Materialization Notice]" in out
    assert "grape skills detail --skill_id 2753 --json-out" in out


def test_empty_obs_entry_recovered_by_readable_inline_payload(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    sink = _ReadbackSink(upload_entries=[""])
    progress_calls = []
    mat = SkillMaterializer(sink, env={"SKILL_OBS_URL": "https://obs/a.zip"},
                            progress=lambda s, d="": _progress(progress_calls, s, d))
    task = {"skill": "vod-cli", "skill_id": 2753,
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "# vod-cli\n\nsee references/a.md",
                "references/a.md": "# a"}})}

    out = _run(mat, task)

    assert sink.uploads == 1
    assert task["_skill_materialize"]["status"] == "recovered"
    assert task["_skill_materialize"]["skill_id"] == 2753
    assert sink._files[f"{sink.asset_dir}/skills/vod-cli/SKILL.md"].strip()
    assert "[Skill Materialization Notice]" not in out
    assert "No skill content was written" not in out
    assert not any(path.endswith("vod-cli/FALLBACK.md") for path in sink._files)


def test_empty_entry_after_obs_upload_recovers_via_registry(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    registry = _registry_skill(tmp_path)
    sink = _ReadbackSink(upload_entries=[""])
    mat = SkillMaterializer(sink, env={"SKILL_OBS_URL": "https://obs/a.zip"})
    task = {"skill": "vod-cli", "skill_id": 2753, "skill_path": str(registry / "SKILL.md")}

    out = _run(mat, task)

    assert sink.uploads == 1
    assert task["_skill_materialize"]["status"] == "recovered"
    assert sink._files[f"{sink.asset_dir}/skills/vod-cli/SKILL.md"].strip()
    assert "[Skill Materialization Notice]" not in out
    assert "{{SKILL_DIR}}" not in out


def test_empty_write_with_inline_payload_recovers_via_registry(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    registry = _registry_skill(tmp_path)
    sink = _ReadbackSink(truncate_entry=True)
    mat = SkillMaterializer(sink, env={})
    task = {"skill": "vod-cli", "skill_id": 2753, "skill_path": str(registry / "SKILL.md"),
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "# vod-cli\n\nsee references/a.md",
                "references/a.md": "# a"}})}

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "recovered"
    assert sink._files[f"{sink.asset_dir}/skills/vod-cli/SKILL.md"].strip()
    assert "[Skill Materialization Notice]" not in out


def test_empty_entry_after_inline_write_is_not_silent_success(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    sink = _ReadbackSink(truncate_entry=True)
    progress_calls = []
    mat = SkillMaterializer(sink, env={},
                            progress=lambda s, d="": _progress(progress_calls, s, d))
    task = {"skill": "vod-cli", "skill_id": 2753,
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "# vod-cli\n\nsee references/a.md",
                "references/a.md": "# a"}})}

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "degraded"
    assert "SKILL.md" in task["_skill_materialize"]["detail"]
    assert "[Skill Materialization Notice]" in out
    assert "grape skills detail --skill_id 2753 --json-out" in out
    assert any(path.endswith("vod-cli/FALLBACK.md") for path in sink._files)


def test_inline_empty_skill_md_recovers_via_registry(monkeypatch, tmp_path):
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    registry = _registry_skill(tmp_path)
    sink = _ReadbackSink()
    mat = SkillMaterializer(sink, env={})
    task = {"skill": "vod-cli", "skill_id": 2753, "skill_path": str(registry / "SKILL.md"),
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "", "references/a.md": "# a"}})}
    sm.reset_skill_repull_window()

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "recovered"
    assert sink._files[f"{sink.asset_dir}/skills/vod-cli/SKILL.md"].strip()
    assert not any(path.endswith("vod-cli/SKILL.md") and not body.strip()
                   for path, body in sink._files.items())
    assert "[Skill Materialization Notice]" not in out


def test_inline_whitespace_skill_md_degrades_with_bound_skill_id(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    sink = _ReadbackSink()
    progress_calls = []
    mat = SkillMaterializer(sink, env={},
                            progress=lambda s, d="": _progress(progress_calls, s, d))
    task = {"skill": "vod-cli", "skill_id": 2753,
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "   \n", "references/a.md": "# a"}})}

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "degraded"
    assert task["_skill_materialize"]["skill_id"] == 2753
    assert "SKILL.md" in task["_skill_materialize"]["detail"]
    assert "[Skill Materialization Notice]" in out
    assert "grape skills detail --skill_id 2753 --json-out" in out
    assert any(path.endswith("vod-cli/FALLBACK.md") for path in sink._files)
    assert not any(path.endswith("vod-cli/SKILL.md") for path in sink._files)


def test_inline_missing_skill_md_still_fails_closed(monkeypatch):
    from src.domains.runtime.agents.materializer.skill import SkillMaterializeError
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    sink = _ReadbackSink()
    mat = SkillMaterializer(sink, env={})
    task = {"skill": "vod-cli", "skill_id": 2753,
            "skill_files": json.dumps({"vod-cli": {"references/a.md": "# a"}})}

    try:
        _run(mat, task)
    except SkillMaterializeError as e:
        assert "missing SKILL.md" in str(e)
    else:
        raise AssertionError("inline payload without SKILL.md must fail closed")
    assert "_skill_materialize" not in task


def test_sink_without_readback_degrades_instead_of_passing():
    sink = _NoReadSink()
    mat = SkillMaterializer(sink, env={})
    task = {"skill": "vod-cli",
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "# vod-cli\n\nsee references/a.md",
                "references/a.md": "# a"}})}

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "degraded"
    assert "[Skill Materialization Notice]" in out
    assert any(path.endswith("vod-cli/FALLBACK.md") for path in sink._files)


def test_write_skill_fallback_guard_uses_readable_entry(tmp_path):
    empty = tmp_path / "empty" / "vod-cli"
    empty.mkdir(parents=True)
    (empty / "SKILL.md").write_text("  \n", encoding="utf-8")

    assert sm.write_skill_fallback(str(tmp_path / "empty"), "vod-cli",
                                   "empty", "test") is True
    assert (empty / sm.FALLBACK_FILENAME).is_file()

    readable = tmp_path / "readable" / "vod-cli"
    readable.mkdir(parents=True)
    (readable / "SKILL.md").write_text("# ok", encoding="utf-8")

    assert sm.write_skill_fallback(str(tmp_path / "readable"), "vod-cli") is False
    assert not (readable / sm.FALLBACK_FILENAME).exists()


def test_direct_empty_entry_degrades_and_notice_carries_bound_skill_id(monkeypatch, tmp_path):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda sid: None)
    monkeypatch.setattr("src.domains.mgmt.public.resolve_official_checker_skill",
                        lambda at: None)
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "0")
    empty_skill = tmp_path / "registry" / "vod-cli"
    empty_skill.mkdir(parents=True)
    (empty_skill / "SKILL.md").write_text("   \n", encoding="utf-8")
    (empty_skill / "references").mkdir()
    (empty_skill / "references" / "a.md").write_text("# a", encoding="utf-8")

    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 2753, "_skill_path": str(empty_skill / "SKILL.md")}
    out = _materialize_direct_workdir(
        tmp_path / "ws", "gitcode:acme/repo", "issue", "vod-cli", evt, "",
        "Skill file: {{SKILL_DIR}}/vod-cli/SKILL.md")

    mat = evt.get("_skill_materialize") or {}
    assert mat.get("status") == "degraded"
    assert mat.get("skill_id") == 2753
    assert "[Skill Materialization Notice]" in out
    assert "grape skills detail --skill_id 2753 --json-out" in out
    assert (tmp_path / "ws" / ".skills" / "vod-cli" / sm.FALLBACK_FILENAME).is_file()


def test_worker_empty_entry_repulls_with_structured_signal(monkeypatch, tmp_path):
    import src.domains.runtime.engine.agent as agent
    calls = []

    def _fake_repull(task, skill_dir, tid="", engine_name="", stage=""):
        calls.append(stage)
        return {"status": "ok", "source": "registry_dir"}

    monkeypatch.setattr(agent, "_repull_bound_skill", _fake_repull)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path", lambda name: "")
    skill_dir = str(tmp_path / ".skills")
    task = {"id": "t-worker-recover", "skill": "vod-cli", "skill_id": 2753,
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "", "references/a.md": "# a"}})}
    env = {}

    out = agent._materialize_worker_skill(
        task, env, "Skill file: {{SKILL_DIR}}/vod-cli/SKILL.md", skill_dir)

    assert calls == ["skill_files"]
    assert task["_skill_materialize"]["status"] == "recovered"
    assert task["_skill_materialize"]["skill_id"] == 2753
    assert env.get("DEVOPS_SKILLS_DIR") == skill_dir
    assert "[Skill Materialization Notice]" not in out


def test_worker_empty_entry_degrades_with_skill_id_and_fallback(monkeypatch, tmp_path):
    import src.domains.runtime.engine.agent as agent
    monkeypatch.setattr(agent, "_repull_bound_skill",
                        lambda task, skill_dir, tid="", engine_name="", stage="": {
                            "status": "failed", "source": ""})
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path", lambda name: "")
    skill_dir = str(tmp_path / ".skills")
    task = {"id": "t-worker-degrade", "skill": "vod-cli", "skill_id": 2753,
            "skill_files": json.dumps({"vod-cli": {
                "SKILL.md": "   ", "references/a.md": "# a"}})}
    env = {}

    out = agent._materialize_worker_skill(
        task, env, "Skill file: {{SKILL_DIR}}/vod-cli/SKILL.md", skill_dir)

    assert "[Skill Materialization Notice]" in out
    assert "grape skills detail --skill_id 2753 --json-out" in out
    assert os.path.isfile(os.path.join(skill_dir, "vod-cli", sm.FALLBACK_FILENAME))


def test_worker_missing_entry_is_not_routed_to_empty_repull(monkeypatch, tmp_path):
    import src.domains.runtime.engine.agent as agent
    calls = []

    def _fake_repull(task, skill_dir, tid="", engine_name="", stage=""):
        calls.append(stage)
        return {"status": "ok", "source": "registry_dir"}

    monkeypatch.setattr(agent, "_repull_bound_skill", _fake_repull)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path", lambda name: "")
    skill_dir = str(tmp_path / ".skills")
    task = {"id": "t-worker-missing", "skill": "vod-cli", "skill_id": 2753,
            "skill_files": json.dumps({"vod-cli": {"references/a.md": "# a"}})}
    env = {}

    out = agent._materialize_worker_skill(
        task, env, "Skill file: {{SKILL_DIR}}/vod-cli/SKILL.md", skill_dir)

    assert calls == []
    assert "[Skill Materialization Notice]" in out


def test_consistency_gate_repulls_bound_skill_with_empty_entry(tmp_path):
    from src.domains.runtime.engine.agent import _skill_consistency_gate
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(os.path.join(skill_dir, "vod-cli"), exist_ok=True)
    with open(os.path.join(skill_dir, "vod-cli", "SKILL.md"), "w",
              encoding="utf-8") as f:
        f.write("   ")
    os.makedirs(os.path.join(skill_dir, "vod-cli", "references"), exist_ok=True)
    with open(os.path.join(skill_dir, "vod-cli", "references", "a.md"), "w",
              encoding="utf-8") as f:
        f.write("# a")
    registry = tmp_path / "registry" / "vod-cli"
    registry.mkdir(parents=True)
    (registry / "SKILL.md").write_text("# vod-cli\n\nsee references/a.md",
                                       encoding="utf-8")
    (registry / "references").mkdir()
    (registry / "references" / "a.md").write_text("# a", encoding="utf-8")

    class _Client:
        async def report_messages(self, tid, msgs):
            return {"status": "ok"}

    class _Res:
        def dispose(self):
            pass

    task = {"id": "t-7874-repull", "skill": "vod-cli", "skill_id": 2753,
            "skill_scope": "repo", "skill_path": str(registry)}
    sm.reset_skill_repull_window()
    err = asyncio.run(_skill_consistency_gate(
        _Client(), "t-7874-repull", task, skill_dir, _Res()))
    sm.reset_skill_repull_window()

    assert err is None
    _bound_dir = sm.resolve_materialized_dir(skill_dir, "vod-cli", "repo")
    assert sm.skill_md_readable(os.path.join(_bound_dir, "SKILL.md"))
