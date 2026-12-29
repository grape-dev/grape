# -*- coding: utf-8 -*-
import asyncio
import io
import json
import os
import zipfile

import pytest

from src.domains.runtime.agents.materializer.skill import (
    SkillMaterializeError,
    SkillMaterializer,
)
from src.domains.runtime.engine import skill_materialize as sm


SKILL = "open-source-compliance-review"
SKILL_MD = """---
name: open-source-compliance-review
version: 1.0.3
---
# Compliance Review

Read references/temp-dir-snippet.md before writing temp files.
"""
SNIPPET = "references/temp-dir-snippet.md"


def _files(include_snippet=True):
    files = {
        "SKILL.md": SKILL_MD,
        "references/review-runbook.md": "# runbook\n",
    }
    if include_snippet:
        files[SNIPPET] = "# snippet\n"
    return files


def _zip(files, root=SKILL):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for rel, content in files.items():
            zf.writestr(f"{root}/{rel}", content)
    return buf.getvalue()


def test_zip_materializes_nested_references(tmp_path):
    root = str(tmp_path / ".skills")
    ok, installed, reason = sm.materialize_skill_zip_atomic(root, _zip(_files()))
    assert ok, reason
    assert installed == [SKILL]
    dst = os.path.join(root, SKILL)
    with open(os.path.join(dst, "SKILL.md"), encoding="utf-8") as f:
        assert "version: 1.0.3" in f.read()
    with open(os.path.join(dst, SNIPPET), encoding="utf-8") as f:
        assert f.read() == "# snippet\n"


def test_files_and_dir_paths_materialize_nested_references(tmp_path):
    files_root = str(tmp_path / "files")
    ok, reason = sm.materialize_skill_files_atomic(
        files_root, SKILL, _files(), skill_id=6167)
    assert ok, reason
    assert os.path.isfile(os.path.join(files_root, SKILL, SNIPPET))

    src = tmp_path / "src" / SKILL
    (src / "references").mkdir(parents=True)
    (src / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
    (src / SNIPPET).write_text("# snippet\n", encoding="utf-8")
    (src / "references" / "review-runbook.md").write_text("# runbook\n", encoding="utf-8")
    dir_root = str(tmp_path / "dir")
    ok, reason = sm.materialize_skill_dir_atomic(dir_root, SKILL, str(src))
    assert ok, reason
    assert os.path.isfile(os.path.join(dir_root, SKILL, SNIPPET))


def test_missing_reference_error_carries_skill_id_version_and_file(tmp_path):
    files = _files(include_snippet=False)
    ok, reason = sm.materialize_skill_files_atomic(
        str(tmp_path / "files"), SKILL, files, skill_id=6167)
    assert not ok
    assert "skill_id=6167" in reason
    assert "version=1.0.3" in reason
    assert SNIPPET in reason

    ok, _installed, reason = sm.materialize_skill_zip_atomic(
        str(tmp_path / "zip"), _zip(files), skill_id=6167)
    assert not ok
    assert "skill_id=6167" in reason
    assert "version=1.0.3" in reason
    assert SNIPPET in reason


class _FailingRefSink:
    def __init__(self, skill_dir):
        self.skill_dir = skill_dir
        self.written = {}

    def write_file(self, dest_dir, rel, content):
        if rel.endswith("review-runbook.md"):
            raise OSError("write refused")
        self.written[f"{dest_dir}/{rel}"] = content

    def read_file(self, path):
        return self.written.get(path)


def test_degrade_keeps_readable_skill_md_and_notice_skill_id(tmp_path):
    sink = _FailingRefSink(str(tmp_path / ".skills"))
    task = {
        "skill": SKILL,
        "skill_id": 6167,
        "skill_files": json.dumps({SKILL: _files()}),
    }
    prompt = asyncio.run(SkillMaterializer(sink, env={}).materialize(
        task, "{{SKILL_DIR}}"))
    assert os.path.join(sink.skill_dir, SKILL, "SKILL.md") in sink.written
    assert os.path.join(sink.skill_dir, SKILL, "FALLBACK.md") not in sink.written
    assert "[Skill Materialization Notice]" in prompt
    assert "skill_id=6167" in prompt
    assert "version=1.0.3" in prompt
    assert "review-runbook.md" in prompt
    assert "zip_url" in prompt
    assert "preserving Unix permission bits" in prompt
    mat = task["_skill_materialize"]
    assert mat["status"] == "degraded"
    assert mat["skill_id"] == 6167
    assert mat["version"] == "1.0.3"


def test_incomplete_payload_reports_structured_error(tmp_path):
    sink = _FailingRefSink(str(tmp_path / ".skills"))
    task = {
        "skill": SKILL,
        "skill_id": 6167,
        "skill_files": json.dumps({SKILL: _files(include_snippet=False)}),
    }
    with pytest.raises(SkillMaterializeError) as exc:
        asyncio.run(SkillMaterializer(sink, env={}).materialize(task, "{{SKILL_DIR}}"))
    msg = str(exc.value)
    assert "skill_id=6167" in msg
    assert "version=1.0.3" in msg
    assert SNIPPET in msg
    assert sink.written == {}


def test_fallback_notice_carries_skill_id_version_and_missing(tmp_path):
    root = str(tmp_path / ".skills")
    assert sm.write_skill_fallback(
        root, SKILL, "missing references", stage="skill_files",
        skill_id=6167, version="1.0.3", missing=[SNIPPET])
    with open(os.path.join(root, SKILL, "FALLBACK.md"), encoding="utf-8") as f:
        body = f.read()
    assert "Skill id: 6167" in body
    assert "Skill version: 1.0.3" in body
    assert f"Missing files: {SNIPPET}" in body
    assert "zip_url" in body
    assert "`content`" in body
    assert "`files`" in body
    assert "preserving Unix permission bits" in body
    assert "404" not in body


def test_worker_skill_files_failure_reason_carries_skill_id_and_fallback_fields(tmp_path, monkeypatch):
    from src.domains.runtime.engine import agent as ra
    import src.kernel.config as cfg

    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    task = {"id": "t-7883-files", "cwd": str(tmp_path), "skill": SKILL,
            "skill_id": 6167,
            "skill_files": json.dumps({SKILL: _files(include_snippet=False)})}
    skill_dir = os.path.join(str(tmp_path), ".skills")

    out = ra._materialize_worker_skill(task, {}, "prompt-body", skill_dir)

    assert "skill_id=6167" in out
    assert "version=1.0.3" in out
    assert SNIPPET in out
    assert "zip_url" in out
    with open(os.path.join(skill_dir, SKILL, "FALLBACK.md"), encoding="utf-8") as f:
        body = f.read()
    assert "Skill id: 6167" in body
    assert "Skill version: 1.0.3" in body
    assert f"Missing files: {SNIPPET}" in body


def test_worker_degrade_notice_carries_skill_id(tmp_path, monkeypatch):
    from src.domains.runtime.engine import agent as ra

    task = {"id": "t-7883", "cwd": str(tmp_path), "skill": SKILL, "skill_id": 6167,
            "skill_obs_url": "https://obs/expired", "skill_files": "{}"}
    env = {}
    skill_dir = os.path.join(str(tmp_path), ".skills")
    monkeypatch.setattr(ra, "_fetch_skill_zip", lambda url, task_id="": None)
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    out = ra._materialize_worker_skill(task, env, "prompt-body", skill_dir)
    assert "skill_id=6167" in out
    with open(os.path.join(skill_dir, SKILL, "FALLBACK.md"), encoding="utf-8") as f:
        assert "Skill id: 6167" in f.read()
