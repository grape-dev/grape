import io
import os
import sys
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest

from fastapi import HTTPException
from src.domains.mgmt.routes.skills import (
    list_sub_skills, read_sub_skill, package_sub_skill)
from src.kernel.session_manager import db, db_lock
from src.domains.runtime.storage import StorageBackend, zip_cache_invalidate

SKILL = "obs-sub-test-skill"
OBJECT_KEY = "skills/user/1001/obs-sub-test-skill.zip"


class FakeStorage(StorageBackend):

    def __init__(self):
        self.objects = {}
        self.read_count = 0

    def backend_name(self):
        return "obs"

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def read_bytes(self, key):
        self.read_count += 1
        return self.objects.get(key)

    def exists(self, key):
        return key in self.objects

    def list_keys(self, prefix):
        return [k for k in self.objects if k.startswith(prefix)]

    def delete_object(self, key):
        return self.objects.pop(key, None) is not None

    def temporary_url(self, key, expires=300):
        return f"https://obs.test/{key}"

    def copy_object(self, src, dst):
        if src in self.objects:
            self.objects[dst] = self.objects[src]
            return True
        return False

    def save_stream(self, key, source):
        return key

    def read_file(self, key, local_path):
        return False

    def delete_prefix(self, prefix):
        return 0


def _make_pkg_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{SKILL}/SKILL.md",
                    f"---\nname: {SKILL}\ndescription: pkg\n---\n\n## 主技能")
        zf.writestr(f"{SKILL}/references/sub1/SKILL.md",
                    "---\nname: 子技能一\ndescription: sub one\n---\n\nsub1 content")
        zf.writestr(f"{SKILL}/references/sub1/references/extra.md", "extra doc")
        zf.writestr(f"{SKILL}/references/sub1/references/nested/deep.md", "not top-level")
        zf.writestr(f"{SKILL}/references/sub2/SKILL.md",
                    "---\nname: sub-two\ndescription: sub two\n---\n\nsub2 content")
    return buf.getvalue()


def _insert_skill(skill_name, scope, owner_id, skill_path, file_path):
    with db_lock:
        db.execute(
            "INSERT INTO skill (skill_name, display_name, description, agent_type,"
            " skill_path, file_path, scope, owner_id, is_active)"
            " VALUES (?,?,?,?,?,?,?,?,1)",
            (skill_name, "", "", "", skill_path, file_path, scope, owner_id))
        db.commit()
        row = db.execute("SELECT id FROM skill WHERE skill_name=? AND scope=? AND owner_id=?",
                         (skill_name, scope, owner_id)).fetchone()
    return row[0]


@pytest.fixture()
def obs_env(monkeypatch):
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'obs-sub-test%'"
                   " OR (skill_name='huawei-cloud' AND owner_id='issue-448-test')")
        db.commit()
    zip_cache_invalidate(OBJECT_KEY)
    fake = FakeStorage()
    fake.objects[OBJECT_KEY] = _make_pkg_zip()
    monkeypatch.setattr("src.domains.runtime.storage.get_skill_storage", lambda: fake)
    yield fake
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'obs-sub-test%'")
        db.commit()
    zip_cache_invalidate(OBJECT_KEY)


def test_list_sub_skills_from_obs(obs_env):
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    result = list_sub_skills(sid, user={"id": "1001"})
    names = [s["name"] for s in result["sub_skills"]]
    assert names == ["sub1", "sub2"], f"unexpected subs: {result}"
    sub1 = result["sub_skills"][0]
    assert sub1["display_name"] == "子技能一"
    assert sub1["description"] == "sub one"
    assert sub1["file_count"] == 3, f"file_count wrong: {sub1}"
    assert sub1["readable"] is True, f"OBS 枚举项必然可读: {sub1}"


def test_read_sub_skill_from_obs(obs_env):
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    result = read_sub_skill(sid, "sub1", user={"id": "1001"})
    assert "sub1 content" in result["content"]
    refs = {r["name"]: r["content"] for r in result["references"]}
    assert refs == {"extra.md": "extra doc"}, f"refs wrong: {refs}"


def test_package_sub_from_obs(obs_env):
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    result = package_sub_skill(sid, "sub1", user={"id": "1001"})
    assert result["type"] == "package-sub"
    assert result["display_name"] == "子技能一"
    assert result["description"] == "sub one"
    assert "sub1 content" in result["content"]


def test_official_local_dir_priority(obs_env):
    obs_env.objects[OBJECT_KEY] = b"not-a-zip"
    sid = _insert_skill("huawei-cloud", "official", "issue-448-test",
                        "sre/app-release/huawei-cloud", OBJECT_KEY)
    result = list_sub_skills(sid, user={"id": "1"})
    assert result["sub_skills"], "official local sub-skills should be listed"
    assert obs_env.read_count == 0, "official local path must not read OBS"


def test_zip_cache_hit_no_refetch(obs_env):
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    list_sub_skills(sid, user={"id": "1001"})
    list_sub_skills(sid, user={"id": "1001"})
    assert obs_env.read_count == 1, f"expected 1 storage read, got {obs_env.read_count}"


def test_storage_disabled_503(monkeypatch):
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'obs-sub-test%'")
        db.commit()
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    monkeypatch.setattr("src.domains.runtime.storage.get_skill_storage", lambda: None)
    with pytest.raises(HTTPException) as exc:
        list_sub_skills(sid, user={"id": "1001"})
    assert exc.value.status_code == 503
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'obs-sub-test%'")
        db.commit()


def test_legacy_user_skill_without_object_key_empty(monkeypatch):
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'obs-sub-test%'")
        db.commit()
    sid = _insert_skill("obs-sub-test-legacy", "user", "1001", "some/local/path", "")
    monkeypatch.setattr("src.domains.runtime.storage.get_skill_storage", lambda: None)
    result = list_sub_skills(sid, user={"id": "1001"})
    assert result == {"skill_name": "obs-sub-test-legacy", "sub_skills": []}
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'obs-sub-test%'")
        db.commit()


def test_sub_name_traversal_404(obs_env):
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    with pytest.raises(HTTPException) as exc:
        read_sub_skill(sid, "../" + SKILL, user={"id": "1001"})
    assert exc.value.status_code == 404


def test_sub_not_in_zip_404(obs_env):
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    with pytest.raises(HTTPException) as exc:
        read_sub_skill(sid, "nope", user={"id": "1001"})
    assert exc.value.status_code == 404


def test_official_read_and_package_sub_local_priority(obs_env):
    obs_env.objects[OBJECT_KEY] = b"not-a-zip"
    sid = _insert_skill("huawei-cloud", "official", "issue-448-test",
                        "sre/app-release/huawei-cloud", OBJECT_KEY)
    result = read_sub_skill(sid, "huawei-ecs", user={"id": "1"})
    assert "description:" in result["content"], "official read_sub must come from local dir"
    pkg = package_sub_skill(sid, "huawei-ecs", user={"id": "1"})
    assert pkg["type"] == "package-sub" and "description:" in pkg["content"]
    assert obs_env.read_count == 0, "official local path must not read OBS"


def test_package_sub_traversal_404(obs_env):
    sid = _insert_skill(SKILL, "user", "1001", "skills/user/1001/x.zip", OBJECT_KEY)
    with pytest.raises(HTTPException) as exc:
        package_sub_skill(sid, "../" + SKILL, user={"id": "1001"})
    assert exc.value.status_code == 404


def test_sub_skill_list_readable_and_detail_404(tmp_path, monkeypatch):
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'local-sub-test%'")
        db.commit()

    ref_dir = tmp_path / "references"
    (ref_dir / "empty_dir").mkdir(parents=True)
    (ref_dir / "empty_dir" / "helper.md").write_text("helper", encoding="utf-8")
    (ref_dir / "valid_sub").mkdir()
    (ref_dir / "valid_sub" / "SKILL.md").write_text(
        "---\nname: valid_sub\ndescription: valid\n---\n\nvalid content", encoding="utf-8")

    monkeypatch.setattr(
        "src.kernel.config.resolve_official_skill_path",
        lambda skill_name: str(tmp_path / "SKILL.md"))

    sid = _insert_skill("local-sub-test", "official", "issue-509-test", "local-sub-test", "")
    try:
        result = list_sub_skills(sid, user={"id": "1"})
        by_name = {s["name"]: s for s in result["sub_skills"]}
        assert "empty_dir" in by_name, f"empty_dir must be listed (list+annotate), got: {sorted(by_name)}"
        assert "valid_sub" in by_name, f"valid_sub should be listed, got: {sorted(by_name)}"
        assert by_name["empty_dir"]["readable"] is False, f"empty_dir readable must be False: {by_name['empty_dir']}"
        assert by_name["valid_sub"]["readable"] is True
        assert by_name["empty_dir"]["file_count"] == 1, "file_count 口径不变：无 SKILL.md 也统计目录内文件"
        assert by_name["empty_dir"]["display_name"] == "empty_dir"
        assert by_name["empty_dir"]["description"] == ""

        detail = read_sub_skill(sid, "valid_sub", user={"id": "1"})
        assert "valid content" in detail["content"]

        with pytest.raises(HTTPException) as exc:
            read_sub_skill(sid, "empty_dir", user={"id": "1"})
        assert exc.value.status_code == 404
        assert exc.value.detail.get("code") == 404, f"detail 统一包络缺失: {exc.value.detail}"
    finally:
        with db_lock:
            db.execute("DELETE FROM skill WHERE skill_name LIKE 'local-sub-test%'")
            db.commit()
