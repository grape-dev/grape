"""Issue #6784: skill detail GET is read-only for skill_file rows.

A missing official manifest is resolved from the built-in directory and returned
directly; GET performs no write, so SQLite write-lock contention cannot turn the
read into a 503 (`reason=db_busy`).
"""
import os
import sqlite3

import pytest

from src.domains.mgmt.routes import skills as skills_route
from src.domains.mgmt.user import db as user_db


USER = {"id": 1, "username": "tester", "auth_type": "jwt", "org_id": 0}
SID = 42
DETAIL_ROW = ("bundled-a", "Demo Skill", "desc", "coding", "demo-skill", "official",
              "", SID, 0, 0, 0, 0, 0, 0, "")


@pytest.fixture()
def official_skill(tmp_path, monkeypatch):
    skill_dir = tmp_path / "bundled-a"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# bundled-a\n", encoding="utf-8")
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "api.md").write_text("api\n", encoding="utf-8")

    monkeypatch.setattr(skills_route._rt_skills, "read_one_any",
                        lambda name, params=(): {
                            "skill_detail_by_id": DETAIL_ROW,
                            "skill_detail_by_name": DETAIL_ROW,
                            "skill_detail_extra_by_id": ("summary", 3, "2026-12-01",
                                                         "2026-12-02", "u", "u"),
                            "skill_intro_override_by_id": ("{}",),
                            "skill_custom_vars_by_id": ("[]",),
                            "skill_version_latest": ("1.0.0",),
                            "skill_comment_count": (0,),
                            "skill_file_count": (0,),
                            "skill_name_path": ("bundled-a",),
                        }.get(name))
    monkeypatch.setattr(skills_route._rt_skills, "read_all_any", lambda name, params=(): [])
    monkeypatch.setattr(skills_route, "_ensure_skill_scope_visible", lambda *a, **kw: None)
    monkeypatch.setattr(skills_route, "_ensure_official_skill_version",
                        lambda *a, **kw: "1.0.0")
    monkeypatch.setattr(skills_route, "_related_skills", lambda *a, **kw: [])
    monkeypatch.setattr(skills_route, "_skill_category_payload", lambda *a, **kw: "")
    monkeypatch.setattr(skills_route, "_plugin_source_map", lambda: {})
    monkeypatch.setattr(user_db, "get_skill_category", lambda cid: None)
    monkeypatch.setattr(user_db, "is_skill_liked", lambda uid, sid: False)
    monkeypatch.setattr(user_db, "get_skill_scenes", lambda sid: [])

    import src.domains.runtime.public as runtime_public
    monkeypatch.setattr(runtime_public, "get_skill_storage", lambda: None)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda name: (str(skill_dir / "SKILL.md")
                                      if name == "bundled-a" else None))

    def _boom(*_a, **_k):
        raise AssertionError("GET must not rebuild skill_file rows")

    monkeypatch.setattr(skills_route, "_replace_skill_files", _boom)
    return skill_dir


def test_detail_read_path_does_not_write_manifest(official_skill):
    payload = skills_route.get_skill_detail_by_id(SID, user=USER)
    paths = {f["path"] for f in payload["files"]}
    assert "SKILL.md" in paths
    assert "references/api.md" in paths
    assert payload["file_count"] == 2


def test_detail_reads_while_another_connection_holds_write_lock(official_skill):
    db_path = os.environ["DEVOPS_DB_PATH"]
    holder = sqlite3.connect(db_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        payload = skills_route.get_skill_detail_by_id(SID, user=USER)
        assert payload["file_count"] == 2
    finally:
        holder.rollback()
        holder.close()
