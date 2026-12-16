"""Issue #6989：云沙箱技能物化覆盖 repo/user 档 + 失败可读降级。

覆盖（云沙箱侧唯一落盘入口 `SkillMaterializer`）：
- OBS 引用标记（`__obs_key__`）不是文件内容：无签名 URL 时不得写出对象键文本后
  报成功（那份目录里没有 SKILL.md），必须走降级并在技能目录留下可读原因。
- 内联内容按技能完整性判定：缺 SKILL.md / 单文件写失败不得计为物化成功。
- 相对路径校验：载荷里的 `..` 不得写到技能目录之外。
- 既有路径不回归：有签名 URL 走 upload_skill；内容完整时无降级标注。
"""
from __future__ import annotations

import asyncio
import json

from src.domains.runtime.agents.materializer.skill import SkillMaterializer
from src.domains.runtime.engine.skill_materialize import FALLBACK_FILENAME


class _RecordingSink:
    """记录每次写入；`fail_on` 命中的相对路径抛错，模拟远端单文件写失败。"""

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

    def write_file(self, dest_dir, rel, content):
        if self._fail_on and rel.endswith(self._fail_on):
            raise RuntimeError(f"sandbox write refused: {rel}")
        self.writes.append((dest_dir, rel, content))

    def upload_skill(self, obs_url):
        self.uploads.append(obs_url)


class _Progress:
    def __init__(self):
        self.stages = []

    async def __call__(self, stage, detail=""):
        self.stages.append((stage, detail))


def _run(mat, task, prompt="dir={{SKILL_DIR}}"):
    return asyncio.run(mat.materialize(task, prompt))


def test_obs_reference_without_signed_url_degrades_with_readable_reason():
    """引用标记 + 无 SKILL_OBS_URL：不再把对象键当文件写，落 FALLBACK.md 并可读降级。"""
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
    assert "skills/a.zip" in notice_body          # 可读原因带上引用键
    # 恢复命令必须实跑可用：`skills detail --skill` 是 --skill_id 别名，传名字 404；
    # 先按名字检索拿 id，再按 id 取内容。
    assert "grape skills search --q repo-scope-skill" in notice_body
    assert "grape skills detail --skill_id" in notice_body
    assert "grape skills detail --skill repo-scope-skill" not in notice_body
    assert "__obs_key__" not in {rel for _, rel, _ in sink.writes}
    # 结果标记 + 进度阶段 + prompt 提示三处都能看到降级原因
    assert task["_skill_materialize"]["status"] == "degraded"
    assert "without a signed download URL" in task["_skill_materialize"]["detail"]
    assert progress.stages and progress.stages[-1][0] == "skill_materialize_fail"
    assert "[Skill Materialization Notice]" in out and "(degraded)" in out
    assert "{{SKILL_DIR}}" not in out


def test_signed_obs_url_keeps_upload_path():
    """有 claim 现签 URL 时走 upload_skill，不降级、不写 FALLBACK。"""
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
    """内容完整：全部落盘、无降级标注（既有行为）。"""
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


def test_files_without_skill_md_degrade_instead_of_reporting_success():
    """只有 references 没有 SKILL.md：不得计为成功（有目录无内容即本单缺陷）。"""
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    task = {"skill": "repo-scope-skill",
            "skill_files": json.dumps({"repo-scope-skill": {"references/a.md": "# a"}})}

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "degraded"
    assert "SKILL.md missing for: repo-scope-skill" in task["_skill_materialize"]["detail"]
    assert progress.stages[-1][0] == "skill_materialize_fail"
    assert [rel for _, rel, _ in sink.writes
            if rel.endswith(FALLBACK_FILENAME)] == [f"repo-scope-skill/{FALLBACK_FILENAME}"]
    assert "[Skill Materialization Notice]" in out


def test_single_file_write_failure_is_not_reported_as_materialized():
    """SKILL.md 单文件写失败：其余文件写成功也不算物化成功。"""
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
    """SKILL.md 声明的 references 缺席：与引擎侧同判据，不得报成功（REQ-D14 gate）。"""
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    files = {"repo-scope-skill": {"SKILL.md": "# s\n\nsee references/a.md",
                                  "references/b.md": "# b"}}
    task = {"skill": "repo-scope-skill", "skill_files": json.dumps(files)}

    out = _run(mat, task)

    assert task["_skill_materialize"]["status"] == "degraded"
    detail = task["_skill_materialize"]["detail"]
    assert "references declared in SKILL.md not landed for repo-scope-skill" in detail
    assert "references/a.md" in detail
    assert progress.stages[-1][0] == "skill_materialize_fail"
    assert "[Skill Materialization Notice]" in out
    # 声明引用缺席不是写失败：SKILL.md 已落地 → 不写 FALLBACK（引擎侧存在守卫同向），
    # 文案必须按这个实况说「正文在、引用缺、勿照引用执行」，不得声称 FALLBACK.md 存在。
    rels = [rel for _, rel, _ in sink.writes]
    assert "repo-scope-skill/SKILL.md" in rels
    assert f"repo-scope-skill/{FALLBACK_FILENAME}" not in rels
    assert "No usable skill content landed" not in out
    assert f"{FALLBACK_FILENAME} under those skill directories carries the reason" not in out
    assert "SKILL.md landed for: repo-scope-skill" in out
    assert "do not follow the references in it" in out
    assert "grape skills search --q" in out


def test_write_failure_withholds_skill_md_from_half_written_dir():
    """条目写失败 → 入口文件SKILL.md不落地，目录里没有可读的残缺正文（F2 回滚替代）。"""
    sink = _RecordingSink(asset_dir="/home/user/.grape-assets", fail_on="references/a.md")
    progress = _Progress()
    mat = SkillMaterializer(sink, env={}, progress=progress)
    files = {"repo-scope-skill": {"SKILL.md": "# s\n\nsee references/a.md",
                                  "references/a.md": "# a"}}
    task = {"skill": "repo-scope-skill", "skill_files": json.dumps(files)}

    out = _run(mat, task)

    rels = [rel for _, rel, _ in sink.writes]
    assert "repo-scope-skill/SKILL.md" not in rels
    assert rels == [f"repo-scope-skill/{FALLBACK_FILENAME}"]
    assert task["_skill_materialize"]["status"] == "degraded"
    assert "write failed" in task["_skill_materialize"]["detail"]
    # 文案与目录实况一致：不声称有可用内容，也不声称目录只有 FALLBACK.md
    assert "No usable skill content landed for: repo-scope-skill" in out
    assert "holds only" not in out
    assert "grape skills search --q" in out


def test_cloud_result_carries_skill_materialize_status():
    """云沙箱回传结果带上降级事实（与直发端 skill_materialize_status 同名，F3）。"""
    from src.domains.runtime.engine.cloud_worker import merge_skill_materialize_status

    task = {"skill": "repo-scope-skill",
            "_skill_materialize": {"status": "degraded", "detail": "write failed",
                                   "skill_dir": "/home/user/.grape-assets/skills"}}
    result = merge_skill_materialize_status({"exit_code": 0, "text": "done"}, task)

    assert result["skill_materialize_status"] == "degraded"
    assert result["skill_materialize"]["detail"] == "write failed"
    assert result["text"] == "done"          # 不覆盖引擎自身结果字段
    # 未降级（无标记）与非 dict 结果不注入噪声字段
    assert "skill_materialize_status" not in merge_skill_materialize_status({"text": "x"}, {})
    assert merge_skill_materialize_status(None, task) is None


def test_rel_path_traversal_is_refused():
    """载荷里的 `..` 不得落到技能目录之外（与引擎侧 `_normalize_rel_path` 同源）。"""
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
    """绑定名但平台未下发任何载荷：只留痕（沙箱镜像可能自带该技能），不加 prompt 噪声。"""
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
    """CS3-08 Suggestion（2026-12-16）：入口判据精确剥离 ``./`` 前缀，
    ``.SKILL.md`` / ``../../SKILL.md`` 不再被字符集 lstrip 误判成入口。"""
    from src.domains.runtime.agents.materializer import skill as _skill_mod
    assert _skill_mod._is_entry_rel("SKILL.md")
    assert _skill_mod._is_entry_rel("./SKILL.md")
    assert _skill_mod._is_entry_rel("  ./SKILL.md ")
    assert not _skill_mod._is_entry_rel(".SKILL.md")
    assert not _skill_mod._is_entry_rel("../../SKILL.md")
    assert not _skill_mod._is_entry_rel("docs/SKILL.md")
