from __future__ import annotations

import asyncio
import json

import pytest

from src.domains.runtime.agents.materializer.skill import (
    SkillMaterializeError,
    SkillMaterializer,
)
from src.domains.runtime.engine.skill_materialize import FALLBACK_FILENAME


class _RecordingSink:

    def __init__(self, *, repo_dir="/home/user/repo", skill_dir="", asset_dir="",
                 fail_on: str = ""):
        self.repo_dir = repo_dir
        self.skill_dir = skill_dir
        self.asset_dir = asset_dir
        self.project_info_dir = ""
        self.knowledge_dir = ""
        self.writes = []
        self.uploads = []
        self._fail_on = fail_on
        self._files = {}

    def write_file(self, dest_dir, rel, content):
        if self._fail_on and rel.endswith(self._fail_on):
            raise RuntimeError(f"sandbox write refused: {rel}")
        self.writes.append((dest_dir, rel, content))
        self._files[f"{dest_dir}/{rel}"] = content

    def upload_skill(self, obs_url):
        self.uploads.append(obs_url)
        self._files[f"{self.asset_dir}/skills/repo-scope-skill/SKILL.md"] = "# s"

    def read_file(self, path):
        if path in self._files:
            return self._files[path]
        raise FileNotFoundError(path)


class _Progress:
    def __init__(self):
        self.stages = []

    async def __call__(self, stage, detail=""):
        self.stages.append((stage, detail))


def _run(mat, task, prompt="dir={{SKILL_DIR}}"):
    return asyncio.run(mat.materialize(task, prompt))


def test_obs_reference_without_signed_url_degrades_with_readable_reason():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    task = {"skill": "repo-scope-skill",
            "skill_files": json.dumps({"repo-scope-skill": {"__obs_key__": "skills/a.zip"}})}

    out = _run(mat, task)

    skill_root = "/home/user/.grape-assets/skills"
    assert [(d, rel) for d, rel, _ in sink.writes] == [(skill_root,
                                                        f"repo-scope-skill/{FALLBACK_FILENAME}")]
    notice_body = sink.writes[0][2]
    assert "skills/a.zip" in notice_body
    assert "grape skills search --q repo-scope-skill" in notice_body
    assert "grape skills detail --skill_id" in notice_body
    assert "zip_url" in notice_body
    assert "content" in notice_body
    assert "files" in notice_body
    assert "404" not in notice_body
    assert "__obs_key__" not in {rel for _, rel, _ in sink.writes}
    assert task["_skill_materialize"]["status"] == "degraded"
    assert "without a signed download URL" in task["_skill_materialize"]["detail"]
    assert progress.stages and progress.stages[-1][0] == "skill_materialize_fail"
    assert "[Skill Materialization Notice]" in out and "(degraded)" in out
    assert "{{SKILL_DIR}}" not in out


def test_signed_obs_url_keeps_upload_path():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={"SKILL_OBS_URL": "https://obs/a.zip"}, progress=progress)
    task = {"skill": "repo-scope-skill",
            "skill_files": json.dumps({"repo-scope-skill": {"__obs_key__": "skills/a.zip"}})}

    out = _run(mat, task)

    assert sink.uploads == ["https://obs/a.zip"]
    assert sink.writes == []
    assert "_skill_materialize" not in task
    assert progress.stages[0][0] == "skill_uploaded"
    assert out == f"dir=/home/user/.grape-assets/skills"


def test_complete_inline_files_materialize_without_degradation():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    files = {"repo-scope-skill": {"SKILL.md": "# s", "references/a.md": "# a"}}
    task = {"skill": "repo-scope-skill", "skill_files": json.dumps(files)}

    out = _run(mat, task)

    assert sorted(rel for _, rel, _ in sink.writes) == ["repo-scope-skill/SKILL.md",
                                                        "repo-scope-skill/references/a.md"]
    assert "_skill_materialize" not in task
    assert progress.stages[-1][0] == "skill_materialized"
    assert "[Skill Materialization Notice]" not in out


def test_files_without_skill_md_fails_closed_instead_of_reporting_success():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    task = {"skill": "repo-scope-skill",
            "skill_files": json.dumps({"repo-scope-skill": {"references/a.md": "# a"}})}

    with pytest.raises(SkillMaterializeError) as exc:
        _run(mat, task)

    assert "SKILL.md" in str(exc.value)
    assert sink.writes == []
    assert progress.stages[-1][0] == "skill_materialize_fail"


def test_single_file_write_failure_is_not_reported_as_materialized():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets", fail_on="SKILL.md")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    task = {"skill": "repo-scope-skill",
            "skill_files": json.dumps({"repo-scope-skill": {"SKILL.md": "# s",
                                                            "references/a.md": "# a"}})}

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "degraded"
    assert "write failed" in task["_skill_materialize"]["detail"]
    assert progress.stages[-1][0] == "skill_materialize_fail"
    assert "[Skill Materialization Notice]" in out


def test_reference_declared_by_skill_md_must_land():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    files = {"repo-scope-skill": {"SKILL.md": "# s\n\nsee references/a.md",
                                  "references/b.md": "# b"}}
    task = {"skill": "repo-scope-skill", "skill_files": json.dumps(files)}

    with pytest.raises(SkillMaterializeError) as exc:
        _run(mat, task)

    _reason = str(exc.value)
    assert "references/a.md" in _reason
    assert "references/b.md" not in _reason
    assert sink.writes == []
    assert progress.stages[-1][0] == "skill_materialize_fail"


def test_write_failure_keeps_skill_md_and_marks_degraded():
    """条目写失败 → 仍落盘可读 SKILL.md 作为最小可用内容，Notice 说明引用缺失且带 skill_id。"""
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets", fail_on="references/a.md")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    files = {"repo-scope-skill": {"SKILL.md": "# s\n\nsee references/a.md",
                                  "references/a.md": "# a"}}
    task = {"skill": "repo-scope-skill", "skill_id": 6167,
            "skill_files": json.dumps(files)}

    out = _run(mat, task)

    rels = [rel for _, rel, _ in sink.writes]
    assert "repo-scope-skill/SKILL.md" in rels
    assert rels == ["repo-scope-skill/SKILL.md"]
    assert task["_skill_materialize"]["status"] == "degraded"
    assert "write failed" in task["_skill_materialize"]["detail"]
    assert "references/a.md" in out
    assert "skill_id=6167" in out
    # 文案与目录实况一致：不声称没有可用内容，也不声称目录只有 FALLBACK.md
    assert "No usable skill content landed for: repo-scope-skill" not in out
    assert "holds only" not in out
    assert "grape skills search --q" in out
    assert "zip_url" in out
    assert "preserving Unix permission bits" in out


def test_cloud_result_carries_skill_materialize_status():
    from src.domains.runtime.engine.cloud_worker import merge_skill_materialize_status

    task = {"skill": "repo-scope-skill",
            "_skill_materialize": {"status": "degraded", "detail": "write failed",
                                   "skill_dir": "/home/user/.grape-assets/skills"}}
    result = merge_skill_materialize_status({"exit_code": 0, "text": "done"}, task)

    assert result["skill_materialize_status"] == "degraded"
    assert result["skill_materialize"]["detail"] == "write failed"
    assert result["text"] == "done"
    assert "skill_materialize_status" not in merge_skill_materialize_status({"text": "x"}, {})
    assert merge_skill_materialize_status(None, task) is None


def test_rel_path_traversal_is_refused():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    mat = SkillMaterializer(sink, env={}, progress=_Progress())
    task = {"skill": "repo-scope-skill",
            "skill_files": json.dumps({"repo-scope-skill": {"SKILL.md": "# s",
                                                            "../escape.md": "x"}})}

    _run(mat, task)

    assert all("escape" not in rel for _, rel, _ in sink.writes)
    assert task["_skill_materialize"]["status"] == "degraded"
    assert "illegal relative path" in task["_skill_materialize"]["detail"]


def test_bound_skill_without_payload_only_leaves_trace():
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    task = {"skill": "official-in-image"}

    out = _run(mat, task)

    assert sink.writes == []
    assert "_skill_materialize" not in task
    assert progress.stages[-1][0] == "skill_materialize_fail"
    assert out == "dir=/home/user/.grape-assets/skills"

def test_entry_predicate_rejects_dotfile_and_parent_paths():
    from src.domains.runtime.agents.materializer import skill as _skill_mod
    assert _skill_mod._is_entry_rel("SKILL.md")
    assert _skill_mod._is_entry_rel("./SKILL.md")
    assert _skill_mod._is_entry_rel("  ./SKILL.md ")
    assert not _skill_mod._is_entry_rel(".SKILL.md")
    assert not _skill_mod._is_entry_rel("../../SKILL.md")
    assert not _skill_mod._is_entry_rel("docs/SKILL.md")
