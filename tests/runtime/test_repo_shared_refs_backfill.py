import io
import os
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.domains.runtime.engine.skill_materialize import (
    materialize_skill_zip_atomic, validate_skill_dir)
from src.domains.runtime.storage import skill_sync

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
    tmp = tempfile.mkdtemp()
    repo, _skills, skill_dir = _build(tmp, [SNIPPET, OTHER])

    before = _names(skill_sync._pack_skill_zip(skill_dir))
    assert SNIPPET not in before and OTHER not in before

    assert skill_sync._backfill_refs_into(skill_dir, repo) == 2
    assert skill_sync._backfill_refs_into(skill_dir, repo) == 0

    after = skill_sync._pack_skill_zip(skill_dir)
    names = _names(after)
    assert SKILL + "/" + SNIPPET in names and SKILL + "/" + OTHER in names

    root = tempfile.mkdtemp()
    ok, installed, reason = materialize_skill_zip_atomic(root, after)
    assert ok, reason
    assert installed == [SKILL]
    assert os.path.isfile(os.path.join(root, SKILL, SNIPPET))


def test_backfilled_refs_skipped_only_when_absent_from_baseline():
    tmp = tempfile.mkdtemp()
    repo, _skills, skill_dir = _build(tmp, [SNIPPET])
    baseline = os.path.join(tmp, "baseline", SKILL)
    os.makedirs(baseline)

    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset()
    skill_sync._backfill_refs_into(skill_dir, repo)
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset({SNIPPET})

    _write(os.path.join(baseline, SNIPPET), open(os.path.join(repo, SNIPPET), encoding="utf-8").read())
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset()


def test_local_edit_returns_ref_to_hash_comparison():
    tmp = tempfile.mkdtemp()
    repo, _skills, skill_dir = _build(tmp, [SNIPPET])
    skill_sync._backfill_refs_into(skill_dir, repo)
    baseline = os.path.join(tmp, "baseline", SKILL)
    os.makedirs(baseline)
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset({SNIPPET})
    _write(os.path.join(skill_dir, SNIPPET), "# locally edited\n")
    assert skill_sync._backfilled_refs(skill_dir, repo, baseline) == frozenset()


def test_traversal_reference_rejected():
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
    _write(os.path.join(baseline, "scripts", "run.sh"), "#!/bin/sh\necho hi\n")
    return skill_sync._pack_skill_zip(skill_dir), baseline


def test_backfilled_ref_is_not_official_drift():
    tmp = tempfile.mkdtemp()
    zip_bytes, baseline = _drift_case(tmp)
    out = os.path.join(tmp, "out")
    ok, installed, reason = materialize_skill_zip_atomic(
        out, zip_bytes, baseline_dir=baseline, scope="official", meta={})
    assert ok, reason
    assert installed == [SKILL]


def test_uncited_extra_file_still_trips_drift_gate():
    tmp = tempfile.mkdtemp()
    zip_bytes, baseline = _drift_case(tmp, stray=True)
    ok, _installed, reason = materialize_skill_zip_atomic(
        os.path.join(tmp, "out"), zip_bytes, baseline_dir=baseline, scope="official", meta={})
    assert not ok
    assert "scripts/extra.sh" in reason


def test_unfillable_missing_ref_still_blocks():
    d = tempfile.mkdtemp()
    _write(os.path.join(d, "SKILL.md"), "# x\n\n见 `references/nope.md`\n")
    ok, missing, _extra, _vd = validate_skill_dir(d, [])
    assert not ok and "references/nope.md" in missing
