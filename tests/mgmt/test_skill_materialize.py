import os
import json
import subprocess
import shutil
import stat
import zipfile
import io

import pytest

from src.domains.runtime.engine import skill_materialize as sm


SKILL_MD = """---
name: demo-skill
---
# Demo Skill

Read references/runbook.md and references/extra.md before use.
"""


def _mk_files(with_refs=True):
    files = {"SKILL.md": SKILL_MD}
    if with_refs:
        files["references/runbook.md"] = "# runbook"
        files["references/extra.md"] = "# extra"
    return files


def _mk_zip(files, root="demo-skill"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for rel, content in files.items():
            zf.writestr(f"{root}/{rel}", content)
    return buf.getvalue()


@pytest.fixture
def skills_root(tmp_path):
    d = tmp_path / ".skills"
    d.mkdir()
    return str(d)



def test_materialize_files_atomic_success(skills_root):
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok, reason
    dst = os.path.join(skills_root, "demo-skill")
    assert os.path.isfile(os.path.join(dst, "SKILL.md"))
    assert os.path.isfile(os.path.join(dst, "references/runbook.md"))
    assert not [p for p in os.listdir(skills_root) if p.startswith(sm.TMP_PREFIX)]


def test_materialize_zip_atomic_success(skills_root):
    ok, skills, reason = sm.materialize_skill_zip_atomic(skills_root, _mk_zip(_mk_files()))
    assert ok, reason
    assert "demo-skill" in skills
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "SKILL.md"))


def test_materialize_zip_restores_unix_mode(skills_root):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zi = zipfile.ZipInfo("demo-skill/run.sh")
        zi.external_attr = (0o755 | stat.S_IFREG) << 16
        zf.writestr(zi, "#!/bin/sh\n")
        zf.writestr("demo-skill/SKILL.md", "# plain skill without references\n")
    ok, _skills, reason = sm.materialize_skill_zip_atomic(skills_root, buf.getvalue())
    assert ok, reason
    mode = os.stat(os.path.join(skills_root, "demo-skill", "run.sh")).st_mode
    assert mode & 0o111


def test_materialize_local_dir_atomic_success(skills_root, tmp_path):
    src = tmp_path / "official" / "demo-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (src / "references").mkdir()
    (src / "references" / "runbook.md").write_text("# runbook", encoding="utf-8")
    (src / "references" / "extra.md").write_text("# extra", encoding="utf-8")
    ok, reason = sm.materialize_skill_dir_atomic(skills_root, "demo-skill", str(src))
    assert ok, reason
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "references", "extra.md"))



def test_files_missing_skill_md_fails(skills_root):
    files = _mk_files(with_refs=True)
    files.pop("SKILL.md")
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", files)
    assert not ok
    assert "SKILL.md" in reason
    assert not os.path.isdir(os.path.join(skills_root, "demo-skill"))


def test_files_missing_references_fails(skills_root):
    files = {"SKILL.md": SKILL_MD}
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", files)
    assert not ok
    assert "references/" in reason


def test_zip_missing_references_fails(skills_root):
    ok, skills, reason = sm.materialize_skill_zip_atomic(skills_root, _mk_zip({"SKILL.md": SKILL_MD}))
    assert not ok
    assert "references/" in reason
    assert not os.path.isdir(os.path.join(skills_root, "demo-skill"))



@pytest.fixture
def official_dir(tmp_path, monkeypatch):
    d = tmp_path / "official-skills" / "demo-skill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (d / "references").mkdir()
    (d / "references" / "runbook.md").write_text("# runbook", encoding="utf-8")
    (d / "references" / "extra.md").write_text("# extra", encoding="utf-8")
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path",
                        lambda name: str(d / "SKILL.md") if name == "demo-skill" else "")
    return str(d)


def test_fallback_to_official(skills_root, official_dir):
    res = sm.materialize_skill_with_fallback(
        skills_root, "demo-skill", lambda: ("files", {"SKILL.md": SKILL_MD}))
    assert res["status"] == "fallback"
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "references", "extra.md"))


def test_degraded_when_fallback_also_fails(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    res = sm.materialize_skill_with_fallback(
        skills_root, "demo-skill", lambda: ("none", "skill zip unavailable"))
    assert res["status"] == "degraded"
    assert "skill zip unavailable" in res["detail"]
    assert not os.path.isdir(os.path.join(skills_root, "demo-skill"))


def test_ok_status_primary_success(skills_root):
    res = sm.materialize_skill_with_fallback(
        skills_root, "demo-skill", lambda: ("files", _mk_files()))
    assert res["status"] == "ok"



def _mk_multi_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("other-skill/SKILL.md", "# no refs\n")
        zf.writestr("demo-skill/SKILL.md", SKILL_MD)
    return buf.getvalue()


def test_zip_partial_success_target_present_ok(skills_root):
    res = sm.materialize_skill_with_fallback(
        skills_root, "other-skill", lambda: ("zip", _mk_multi_zip()))
    assert res["status"] == "ok"
    assert res["skill_dir"] == os.path.join(skills_root, "other-skill")
    assert os.path.isfile(os.path.join(skills_root, "other-skill", "SKILL.md"))


def test_zip_partial_success_target_missing_falls_back(skills_root, official_dir):
    res = sm.materialize_skill_with_fallback(
        skills_root, "demo-skill", lambda: ("zip", _mk_multi_zip()))
    assert res["status"] == "fallback"
    assert "target skill 'demo-skill' not in materialized list" in res["detail"]
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "references", "extra.md"))


def test_zip_partial_success_target_missing_degraded(skills_root, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    res = sm.materialize_skill_with_fallback(
        skills_root, "demo-skill", lambda: ("zip", _mk_multi_zip()))
    assert res["status"] == "degraded"
    assert "target skill 'demo-skill' not in materialized list" in res["detail"]


def test_zip_full_success_target_present(skills_root):
    res = sm.materialize_skill_with_fallback(
        skills_root, "demo-skill", lambda: ("zip", _mk_zip(_mk_files())))
    assert res["status"] == "ok"



def test_atomicity_no_dirty_dir_on_rename_failure(skills_root, monkeypatch):
    def _boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(os, "rename", _boom)
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert not ok
    assert "disk full" in reason
    assert not [p for p in os.listdir(skills_root) if p.startswith(sm.TMP_PREFIX)]
    assert not os.path.isdir(os.path.join(skills_root, "demo-skill"))


def test_idempotent_when_target_valid(skills_root):
    ok, _ = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok
    ok2, reason2 = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok2, reason2
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "SKILL.md"))


def test_empty_target_dir_replaced(skills_root):
    os.makedirs(os.path.join(skills_root, "demo-skill"))
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok, reason
    assert os.path.isfile(os.path.join(skills_root, "demo-skill", "SKILL.md"))



def test_direct_materialize_marks_degradation(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 0, "_skill_path": ""}
    prompt = "Skill file: {{SKILL_DIR}}/demo-skill/SKILL.md"
    out = _materialize_direct_workdir(tmp_path, "gitcode:acme/repo", "issue",
                                      "demo-skill", evt, "", prompt)
    mat = evt.get("_skill_materialize") or {}
    assert mat.get("status") == "degraded"
    assert "[Skill Materialization Notice]" in out
    assert "DEVOPS_SKILLS_DIR" in out
    assert "{{SKILL_DIR}}" not in out


def test_direct_materialize_ok_no_notice(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    official = tmp_path / "off" / "demo-skill"
    official.mkdir(parents=True)
    (official / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (official / "references").mkdir()
    (official / "references" / "runbook.md").write_text("# r", encoding="utf-8")
    (official / "references" / "extra.md").write_text("# e", encoding="utf-8")
    monkeypatch.setattr(cfg, "resolve_official_skill_path",
                        lambda name: str(official / "SKILL.md"))
    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 0, "_skill_path": ""}
    out = _materialize_direct_workdir(tmp_path, "gitcode:acme/repo", "issue",
                                      "demo-skill", evt, "", "{{SKILL_DIR}}/demo-skill/SKILL.md")
    mat = evt.get("_skill_materialize") or {}
    assert mat.get("status") == "ok"
    assert "[Skill Materialization Notice]" not in out



def _mk_checker_dir(tmp_path, name="grape-skill-validator"):
    d = tmp_path / "official" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("# checker skill without references\n", encoding="utf-8")
    return str(d)


def test_agent_type_fallback_success(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    checker = _mk_checker_dir(tmp_path)
    resolver = lambda at: ({"skill_name": "grape-skill-validator", "skill_id": 2789,
                            "skill_dir": checker} if at == "qa" else None)
    res = sm.materialize_skill_with_fallback(
        skills_root, "skill-batch-validator", lambda: ("none", "skill source not found"),
        agent_type="qa", agent_type_fallback=resolver)
    assert res["status"] == "fallback"
    assert res["skill_id"] == 2789
    assert "grape skills detail --skill_id 2789" in res["detail"]
    assert os.path.isfile(os.path.join(skills_root, "grape-skill-validator", "SKILL.md"))
    assert not os.path.isdir(os.path.join(skills_root, "skill-batch-validator"))


def test_agent_type_fallback_resolver_miss_still_degraded(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    res = sm.materialize_skill_with_fallback(
        skills_root, "skill-batch-validator", lambda: ("none", "skill source not found"),
        agent_type="qa", agent_type_fallback=lambda at: None)
    assert res["status"] == "degraded"
    assert "skill source not found" in res["detail"]
    assert not os.path.isdir(os.path.join(skills_root, "skill-batch-validator"))


def test_agent_type_fallback_no_resolver_degraded(skills_root, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    res = sm.materialize_skill_with_fallback(
        skills_root, "skill-batch-validator", lambda: ("none", "skill zip unavailable"))
    assert res["status"] == "degraded"
    assert "skill zip unavailable" in res["detail"]


def test_direct_materialize_agent_type_fallback(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    checker = _mk_checker_dir(tmp_path)
    monkeypatch.setattr(cfg, "resolve_official_skill_path",
                        lambda name: str(tmp_path / "official" / name / "SKILL.md")
                        if name == "grape-skill-validator" else "")
    import src.domains.mgmt.user.db as udb
    monkeypatch.setattr(udb, "resolve_official_checker_skill",
                        lambda at: ({"id": 2789, "skill_name": "grape-skill-validator",
                                     "skill_path": str(checker), "file_path": ""} if at == "qa"
                                    else None))
    monkeypatch.setattr(udb, "get_skill_path",
                        lambda sid: (os.path.join(checker, "SKILL.md") if sid == 2789 else ""))
    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 0, "_skill_path": ""}
    out = _materialize_direct_workdir(tmp_path, "gitcode:acme/repo", "qa",
                                      "skill-batch-validator", evt, "",
                                      "{{SKILL_DIR}}/skill-batch-validator/SKILL.md")
    mat = evt.get("_skill_materialize") or {}
    assert mat.get("status") == "fallback"
    assert mat.get("skill_id") == 2789
    assert "grape skills detail --skill_id 2789" in out
    assert os.path.isfile(os.path.join(str(tmp_path), ".skills",
                                       "grape-skill-validator", "SKILL.md"))
    assert "{{SKILL_DIR}}" not in out



def _read_fallback(skills_root, skill="demo-skill"):
    with open(os.path.join(skills_root, skill, "FALLBACK.md"),
              "r", encoding="utf-8") as f:
        return f.read()


def test_write_skill_fallback_creates_file(skills_root):
    assert sm.write_skill_fallback(skills_root, "demo-skill",
                                    "obs url expired", stage="obs_url")
    content = _read_fallback(skills_root)
    assert "demo-skill" in content
    assert "grape skills search --q demo-skill" in content
    assert "grape skills detail --skill_id" in content
    assert "obs url expired" in content
    assert "obs_url" in content
    assert "NOT a SKILL.md" in content


def test_write_skill_fallback_skips_existing_skill_md(skills_root):
    ok, _ = sm.materialize_skill_files_atomic(skills_root, "demo-skill", _mk_files())
    assert ok
    assert sm.write_skill_fallback(skills_root, "demo-skill", "late failure") is False
    assert not os.path.isfile(os.path.join(skills_root, "demo-skill", "FALLBACK.md"))


def test_write_skill_fallback_empty_name(skills_root):
    assert sm.write_skill_fallback(skills_root, "", "no skill") is False


def test_write_skill_fallback_logs_structured_warning(skills_root, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="src.kernel.config"):
        sm.write_skill_fallback(skills_root, "demo-skill", "conn refused", stage="zip_b64")
    txt = caplog.text
    assert "[skill]" in txt and "demo-skill" in txt
    assert "zip_b64" in txt and "conn refused" in txt


def test_write_skill_fallback_survives_bad_root():
    assert sm.write_skill_fallback("/proc/definitely/not/writable", "demo-skill",
                                    "x", stage="x") is False


def test_direct_materialize_degraded_writes_fallback(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 0, "_skill_path": ""}
    _materialize_direct_workdir(tmp_path, "gitcode:acme/repo", "issue",
                                "demo-skill", evt, "", "{{SKILL_DIR}}/demo-skill/SKILL.md")
    content = _read_fallback(str(tmp_path / ".skills"))
    assert "demo-skill" in content
    assert "grape skills search --q demo-skill" in content
    assert "grape skills detail --skill_id" in content


def test_direct_materialize_ok_no_fallback(skills_root, tmp_path, monkeypatch):
    import src.kernel.config as cfg
    official = tmp_path / "off" / "demo-skill"
    official.mkdir(parents=True)
    (official / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (official / "references").mkdir()
    (official / "references" / "runbook.md").write_text("# r", encoding="utf-8")
    (official / "references" / "extra.md").write_text("# e", encoding="utf-8")
    monkeypatch.setattr(cfg, "resolve_official_skill_path",
                        lambda name: str(official / "SKILL.md"))
    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 0, "_skill_path": ""}
    _materialize_direct_workdir(tmp_path, "gitcode:acme/repo", "issue",
                                "demo-skill", evt, "", "{{SKILL_DIR}}/demo-skill/SKILL.md")
    assert not os.path.isfile(str(tmp_path / ".skills" / "demo-skill" / "FALLBACK.md"))



def _mk_task(tmp_path, **kw):
    from src.domains.runtime.engine import agent as ra
    task = {"id": "t-607", "cwd": str(tmp_path), "skill": "demo-skill"}
    task.update(kw)
    skill_dir = os.path.join(str(tmp_path), ".skills")
    return ra, task, {}, "prompt-body", skill_dir


def test_worker_obs_fail_and_files_empty_writes_fallback(tmp_path, monkeypatch):
    ra, task, env, prompt, skill_dir = _mk_task(
        tmp_path, skill_obs_url="https://obs/expired", skill_files="{}")
    monkeypatch.setattr(ra, "_fetch_skill_zip", lambda url, task_id="": None)
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    out = ra._materialize_worker_skill(task, env, prompt, skill_dir)
    content = _read_fallback(skill_dir)
    assert "demo-skill" in content
    assert "grape skills search --q demo-skill" in content
    assert "grape skills detail --skill_id" in content
    assert "DEVOPS_SKILLS_DIR" not in env
    assert "grape skills detail" in out
    assert "[Skill Materialization Notice]" in out


def test_worker_zip_without_skill_md_writes_fallback(tmp_path, monkeypatch):
    ra, task, env, prompt, skill_dir = _mk_task(
        tmp_path, skill_obs_url="https://obs/zip", skill_files="{}")
    empty_zip = io.BytesIO()
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("empty-dir/", "")
    monkeypatch.setattr(ra, "_fetch_skill_zip",
                        lambda url, task_id="": empty_zip.getvalue())
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    ra._materialize_worker_skill(task, env, prompt, skill_dir)
    content = _read_fallback(skill_dir)
    assert "demo-skill" in content
    assert "grape skills search --q demo-skill" in content
    assert "grape skills detail --skill_id" in content


def test_worker_success_path_unchanged(tmp_path, monkeypatch):
    ra, task, env, prompt, skill_dir = _mk_task(
        tmp_path, skill_files=json.dumps({"demo-skill": _mk_files()}))
    out = ra._materialize_worker_skill(task, env, prompt, skill_dir)
    assert env.get("DEVOPS_SKILLS_DIR") == skill_dir
    assert "[Skill Materialization Notice]" not in out
    assert os.path.isfile(os.path.join(skill_dir, "demo-skill", "SKILL.md"))
    assert not os.path.isfile(os.path.join(skill_dir, "demo-skill", "FALLBACK.md"))


def test_worker_exception_branch_writes_fallback(tmp_path):
    ra, task, env, prompt, skill_dir = _mk_task(
        tmp_path, skill_files="{broken json")
    ra._materialize_worker_skill(task, env, prompt, skill_dir)
    content = _read_fallback(skill_dir)
    assert "demo-skill" in content
    assert "grape skills search --q demo-skill" in content
    assert "grape skills detail --skill_id" in content
    assert "exception" in content



def test_zip_materialize_preserves_dot_files(skills_root):
    files = {"SKILL.md": "# plain skill without references\n",
             ".gitignore": "dist/\n",
             ".grader/rules.md": "# grader rules"}
    ok, skills, reason = sm.materialize_skill_zip_atomic(skills_root, _mk_zip(files))
    assert ok, reason
    assert "demo-skill" in skills
    dst = os.path.join(skills_root, "demo-skill")
    with open(os.path.join(dst, ".gitignore"), encoding="utf-8") as f:
        assert f.read() == "dist/\n"
    assert os.path.isfile(os.path.join(dst, ".grader", "rules.md"))


@pytest.mark.parametrize("key", ["./.gitignore", ".gitignore"])
def test_files_materialize_preserves_dotfile(skills_root, key):
    files = {"SKILL.md": "# plain skill without references\n", key: "dist/\n"}
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", files)
    assert ok, reason
    dst = os.path.join(skills_root, "demo-skill")
    assert os.path.isfile(os.path.join(dst, ".gitignore"))
    assert not os.path.exists(os.path.join(dst, "gitignore"))


def test_dir_materialize_preserves_dot_files(skills_root, tmp_path):
    src = tmp_path / "official" / "demo-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text("# plain skill without references\n", encoding="utf-8")
    (src / ".gitignore").write_text("dist/\n", encoding="utf-8")
    (src / ".grader").mkdir()
    (src / ".grader" / "rules.md").write_text("# grader rules", encoding="utf-8")
    ok, reason = sm.materialize_skill_dir_atomic(skills_root, "demo-skill", str(src))
    assert ok, reason
    dst = os.path.join(skills_root, "demo-skill")
    assert os.path.isfile(os.path.join(dst, ".gitignore"))
    assert os.path.isfile(os.path.join(dst, ".grader", "rules.md"))


@pytest.mark.parametrize("bad", ["../evil", "/abs/path", "C:\\x"])
def test_illegal_relative_path_rejected(skills_root, tmp_path, bad):
    src = tmp_path / "src-skill"
    src.mkdir()
    (src / "SKILL.md").write_text("# plain skill without references\n", encoding="utf-8")
    ok, missing, _extra, _vd = sm.validate_skill_dir(str(src), [bad])
    assert not ok
    assert bad in missing

    ok, reason = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill",
        {bad: "x", "SKILL.md": "# plain skill without references\n"})
    assert not ok
    assert reason == f"illegal relative path: {bad}"
    assert not os.path.isdir(os.path.join(skills_root, "demo-skill"))
    assert not os.path.exists(os.path.join(tmp_path, "evil"))
    assert not os.path.exists(os.path.join(skills_root, "evil"))
    assert not [p for p in os.listdir(skills_root) if p.startswith(sm.TMP_PREFIX)]


def test_unparseable_skill_files_degrades_without_raising():
    from src.domains.runtime.agents.materializer.skill import SkillMaterializer

    class _FakeMaterializer(SkillMaterializer):
        def __init__(self):
            self._log_tag = "[test] "

    mat = _FakeMaterializer()
    content, refs = mat._split_skill_files("not-a-json{payload")
    assert content == {} and refs == {}


def test_materialize_files_preserves_lf_script_and_runs_bash(skills_root):
    script = "#!/bin/sh\nprintf 'lf-ok\\n'\n"
    files = {"SKILL.md": "# plain skill without references\n",
             "scripts/run.sh": script}
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", files)
    assert ok, reason
    run_sh = os.path.join(skills_root, "demo-skill", "scripts", "run.sh")
    with open(run_sh, "rb") as f:
        raw = f.read()
    assert raw == script.encode("utf-8")
    assert b"\r" not in raw
    if shutil.which("bash"):
        proc = subprocess.run(["bash", run_sh], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == "lf-ok\n"


def test_materialize_files_preserves_crlf_bytes(skills_root):
    payload = "line-one\r\nline-two\r\n"
    files = {"SKILL.md": "# plain skill without references\n",
             "notes.txt": payload}
    ok, reason = sm.materialize_skill_files_atomic(skills_root, "demo-skill", files)
    assert ok, reason
    with open(os.path.join(skills_root, "demo-skill", "notes.txt"), "rb") as f:
        assert f.read() == payload.encode("utf-8")


def test_pack_skill_dir_preserves_line_endings(tmp_path):
    from src.domains.runtime.engine.service import _pack_skill_dir

    skill_dir = tmp_path / "demo-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_bytes(b"# plain\r\n")
    (skill_dir / "scripts").mkdir()
    (skill_dir / "scripts" / "run.sh").write_bytes(b"#!/bin/sh\nprintf 'ok\\n'\n")

    packed = _pack_skill_dir("demo-skill", str(skill_dir / "SKILL.md"))

    assert packed["demo-skill"]["SKILL.md"] == "# plain\r\n"
    assert packed["demo-skill"]["scripts/run.sh"] == "#!/bin/sh\nprintf 'ok\\n'\n"
