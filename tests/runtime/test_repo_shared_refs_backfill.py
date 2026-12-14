# -*- coding: utf-8 -*-
"""SKILL.md 直接引用仓库根 references/ 下的公共片段时，同步侧必须在打包前把该片段
回填进技能目录：否则包内缺被引用文件，物化校验整包回滚（技能等于没注入）。

回填按「SKILL.md 引用清单 + 仓库根存在性」判定，不在代码里维护文件名名单；
引用路径与物化层用同一套归一/越界校验，技能自带的同名副本不被误判成回填产物。
"""
import io
import os
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.domains.runtime.engine.skill_materialize import (  # noqa: E402
    materialize_skill_zip_atomic, validate_skill_dir)
from src.domains.runtime.storage import skill_sync  # noqa: E402

SKILL = "demo-skill"
SKILL_PATH = "demo/demo-skill"
SNIPPET = "references/temp-dir-snippet.md"
OTHER = "references/common-runbook.md"


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _build(tmp, cited, skill_md=None):
    repo = os.path.join(tmp, "repo")
    skills = os.path.join(tmp, "skills")
    for ref in cited:
        _write(os.path.join(repo, ref), "RUN=$(mktemp -d)\n")
    skill_dir = os.path.join(skills, SKILL_PATH)
    body = skill_md if skill_md is not None else ("# demo\n\n" + "".join("> 见 `%s`。\n" % r for r in cited))
    _write(os.path.join(skill_dir, "SKILL.md"), body)
    _write(os.path.join(skill_dir, "scripts", "run.sh"), "#!/bin/sh\necho hi\n")
    return repo, skills, skill_dir


def _names(zip_bytes):
    return zipfile.ZipFile(io.BytesIO(zip_bytes)).namelist()


def test_backfill_copies_cited_repo_refs_without_whitelist():
    """仓库根新增一个共享片段时，不需要改平台代码也能被回填，且回填后的包能过校验。"""
    tmp = tempfile.mkdtemp()
    repo, _skills, skill_dir = _build(tmp, [SNIPPET, OTHER])

    before = _names(skill_sync._pack_skill_zip(skill_dir))
    assert SNIPPET not in before and OTHER not in before

    assert skill_sync._backfill_refs_into(skill_dir, repo) == 2
    assert skill_sync._backfill_refs_into(skill_dir, repo) == 0  # 幂等

    after = skill_sync._pack_skill_zip(skill_dir)
    names = _names(after)
    assert SKILL + "/" + SNIPPET in names and SKILL + "/" + OTHER in names

    root = tempfile.mkdtemp()
    ok, installed, reason = materialize_skill_zip_atomic(root, after)
    assert ok, reason
    assert installed == [SKILL]
    assert os.path.isfile(os.path.join(root, SKILL, SNIPPET))


def test_backfilled_refs_skipped_only_when_absent_from_baseline():
    """回填产物不进目录比对；技能自带同字节副本仍参与比对（两侧口径必须对称）。"""
    tmp = tempfile.mkdtemp()
    repo, _skills, skill_dir = _build(tmp, [SNIPPET])
    baseline = os.path.join(tmp, "baseline", SKILL)
    os.makedirs(baseline)

    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset()  # 未回填
    skill_sync._backfill_refs_into(skill_dir, repo)
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset({SNIPPET})

    # 技能自带同名同字节副本（基线里也有）→ 不算回填产物，否则远端计入/本地剔除会恒不等
    _write(os.path.join(baseline, SNIPPET), open(os.path.join(repo, SNIPPET), encoding="utf-8").read())
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset()


def test_local_edit_returns_ref_to_hash_comparison():
    """本地副本被改过（不再与仓库根一致）→ 重新参与比对，下一轮会重新同步/打包。"""
    tmp = tempfile.mkdtemp()
    repo, _skills, skill_dir = _build(tmp, [SNIPPET])
    skill_sync._backfill_refs_into(skill_dir, repo)
    baseline = os.path.join(tmp, "baseline", SKILL)
    os.makedirs(baseline)
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset({SNIPPET})
    _write(os.path.join(skill_dir, SNIPPET), "# locally edited\n")
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset()


def test_traversal_reference_rejected():
    """`references/../../x` 这类引用不能被当成可信路径写出技能目录。"""
    tmp = tempfile.mkdtemp()
    repo, _skills, skill_dir = _build(tmp, [], skill_md="# demo\n\n见 `references/../../secret.md`\n")
    _write(os.path.join(repo, "secret.md"), "top secret\n")
    assert skill_sync._backfill_refs_into(skill_dir, repo) == 0
    assert not os.path.exists(os.path.join(tmp, "secret.md"))
    assert not os.path.exists(os.path.join(os.path.dirname(skill_dir), "secret.md"))


def _drift_case(tmp, stray=False):
    repo, _skills, skill_dir = _build(
        tmp, [SNIPPET],
        skill_md="# demo\n\n见 `%s`\n" % SNIPPET)
    skill_sync._backfill_refs_into(skill_dir, repo)
    if stray:
        _write(os.path.join(skill_dir, "scripts", "extra.sh"), "#!/bin/sh\n")
    baseline = os.path.join(tmp, "baseline", SKILL)
    _write(os.path.join(baseline, "SKILL.md"), "# demo\n\n见 `%s`\n" % SNIPPET)
    _write(os.path.join(baseline, "scripts", "run.sh"), "#!/bin/sh\necho hi\n")  # 基线自有文件
    return skill_sync._pack_skill_zip(skill_dir), baseline


def test_backfilled_ref_is_not_official_drift():
    """基线副本尚未回填时，回填产物不能把跨机物化判成 official 漂移（否则仍然装不上）。"""
    tmp = tempfile.mkdtemp()
    zip_bytes, baseline = _drift_case(tmp)
    out = os.path.join(tmp, "out")
    ok, installed, reason = materialize_skill_zip_atomic(
        out, zip_bytes, baseline_dir=baseline, scope="official", meta={})
    assert ok, reason
    assert installed == [SKILL]


def test_uncited_extra_file_still_trips_drift_gate():
    """只放行“被 SKILL.md 引用”的回填片段；私自多加的文件仍被漂移闸门拦下。"""
    tmp = tempfile.mkdtemp()
    zip_bytes, baseline = _drift_case(tmp, stray=True)
    ok, _installed, reason = materialize_skill_zip_atomic(
        os.path.join(tmp, "out"), zip_bytes, baseline_dir=baseline, scope="official", meta={})
    assert not ok
    assert "scripts/extra.sh" in reason


def test_unfillable_missing_ref_still_blocks():
    """回填不了的东西仍然 fail-closed，门禁没被削弱。"""
    d = tempfile.mkdtemp()
    _write(os.path.join(d, "SKILL.md"), "# x\n\n见 `references/nope.md`\n")
    ok, missing, _extra, _vd = validate_skill_dir(d, [])
    assert not ok and "references/nope.md" in missing