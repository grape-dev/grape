import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

import pytest

from src.domains.runtime.storage.skill_sync import sync_official_skills_to_obs, _compute_skill_hash
from src.domains.runtime.storage import StorageBackend


class FakeStorage(StorageBackend):

    def __init__(self):
        self.objects = {}
        self.copied = []
        self.deleted = []

    def backend_name(self):
        return "obs"

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def save_stream(self, key, source):
        with open(source, "rb") as f:
            self.objects[key] = f.read()
        return key

    def read_bytes(self, key):
        return self.objects.get(key)

    def read_file(self, key, local_path):
        data = self.objects.get(key)
        if data is None:
            return False
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as f:
            f.write(data)
        return True

    def exists(self, key):
        return key in self.objects

    def list_keys(self, prefix):
        return [k for k in self.objects if k.startswith(prefix)]

    def delete_object(self, key):
        if key in self.objects:
            self.objects.pop(key, None)
            self.deleted.append(key)
            return True
        return False

    def delete_prefix(self, prefix):
        keys = [k for k in self.objects if k.startswith(prefix)]
        for k in keys:
            self.objects.pop(k, None)
        self.deleted.extend(keys)
        return len(keys)

    def temporary_url(self, key, expires=300):
        return f"https://obs.test/{key}?expires={expires}"

    def copy_object(self, src, dst):
        if src in self.objects:
            self.objects[dst] = self.objects[src]
            self.copied.append((src, dst))
            return True
        return False


class TestSyncOfficialSkillsToObs:

    @pytest.fixture
    def skill_env(self, tmp_path, monkeypatch):
        skills_dir = tmp_path / "skills"
        config_dir = tmp_path / "configs"
        skills_dir.mkdir()
        config_dir.mkdir()

        skill_name = "regression-test-skill"
        skill_path = skill_name
        skill_dir = skills_dir / skill_path
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: regression-test-skill\nversion: 1.0.0\n---\n\n"
            "## 场景\n回归测试用技能\n",
            encoding="utf-8",
        )

        desc = {
            skill_name: {
                "name": skill_name,
                "description": "regression test skill",
                "agent_type": "chat",
                "path": skill_path,
            }
        }
        (config_dir / "skill-description.json").write_text(
            json.dumps(desc, ensure_ascii=False), encoding="utf-8"
        )

        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.CONFIG_DIR", str(config_dir))
        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.SKILLS_DIR", str(skills_dir))

        return {
            "skill_name": skill_name,
            "skill_dir": str(skill_dir),
        }

    def test_upload_invalidates_caches(self, skill_env, monkeypatch):
        fake = FakeStorage()
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)

        zip_calls = []

        def _track_zip_put(object_key, data, content_hash="", skill_id=0):
            zip_calls.append((object_key, data, content_hash))

        monkeypatch.setattr("src.domains.runtime.storage.zip_cache_put", _track_zip_put)

        mem_calls = []

        def _track_mem_invalidate(skill_name):
            mem_calls.append(skill_name)

        monkeypatch.setattr("src.domains.runtime.storage.mem_cache_invalidate", _track_mem_invalidate)

        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_content_hash",
            lambda skill_name, scope="official": (1, "old-different-hash", ""),
        )
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.update_skill_content_hash",
            lambda skill_id, content_hash, file_path="": True,
        )

        result = asyncio.run(sync_official_skills_to_obs())

        assert result["updated"] == 1, f"expected updated=1, got {result}"
        assert result["added"] == 0, result
        assert result["skipped"] == 0, result

        assert len(fake.objects) == 1, f"expected 1 OBS object, got {len(fake.objects)}"
        object_key = list(fake.objects.keys())[0]
        assert object_key.endswith(f"/{skill_env['skill_name']}/{skill_env['skill_name']}.zip"), \
            f"unexpected object_key: {object_key}"
        assert "/skills/official/" in object_key, object_key

        assert len(zip_calls) == 1, f"zip_cache_put should be called once, calls={zip_calls}"
        zip_put_key, zip_put_data, zip_put_hash = zip_calls[0]
        assert zip_put_hash, f"zip_cache_put should receive non-empty content_hash, got: {zip_put_hash}"
        assert zip_put_key == object_key, \
            f"zip_cache_put key mismatch: {zip_put_key} != {object_key}"
        assert zip_put_data == fake.objects[object_key], \
            "zip_cache_put data must match OBS uploaded data"

        assert len(mem_calls) == 1, \
            f"mem_cache_invalidate should be called once, calls={mem_calls}"
        assert mem_calls[0] == object_key, \
            f"mem_cache_invalidate object_key: {mem_calls[0]}"

    def test_skip_does_not_invalidate_caches(self, skill_env, monkeypatch):
        fake = FakeStorage()
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)

        zip_calls = []

        def _track_zip_put(object_key, data, content_hash="", skill_id=0):
            zip_calls.append((object_key, data, content_hash))

        monkeypatch.setattr("src.domains.runtime.storage.zip_cache_put", _track_zip_put)

        mem_calls = []

        def _track_mem_invalidate(skill_name):
            mem_calls.append(skill_name)

        monkeypatch.setattr("src.domains.runtime.storage.mem_cache_invalidate", _track_mem_invalidate)

        real_hash = _compute_skill_hash(skill_env["skill_dir"])
        assert real_hash, "skill hash should not be empty for non-empty skill dir"

        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_content_hash",
            lambda skill_name, scope="official": (1, real_hash, "grape/prod/skills/official/existing.zip"),
        )
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.update_skill_content_hash",
            lambda skill_id, content_hash, file_path="": True,
        )

        result = asyncio.run(sync_official_skills_to_obs())

        assert result["skipped"] == 1, f"expected skipped=1, got {result}"
        assert result["added"] == 0, result
        assert result["updated"] == 0, result

        assert len(zip_calls) == 0, \
            f"zip_cache_put must NOT be called on skip, calls={zip_calls}"
        assert len(mem_calls) == 0, \
            f"mem_cache_invalidate must NOT be called on skip, calls={mem_calls}"

        assert len(fake.objects) == 0, \
            f"OBS should have no objects on skip, got {len(fake.objects)}"

    def test_json_not_found_returns_zeros(self, tmp_path, monkeypatch):
        config_dir = tmp_path / "configs"
        config_dir.mkdir()
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.CONFIG_DIR", str(config_dir))
        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.SKILLS_DIR", str(skills_dir))

        result = asyncio.run(sync_official_skills_to_obs())
        assert result == {"added": 0, "updated": 0, "skipped": 0}, result

    def test_skill_dir_not_found_skipped(self, tmp_path, monkeypatch):
        config_dir = tmp_path / "configs"
        skills_dir = tmp_path / "skills"
        config_dir.mkdir()
        skills_dir.mkdir()

        (config_dir / "skill-description.json").write_text(
            json.dumps({"ghost-skill": {"path": "ghost-skill"}}, ensure_ascii=False),
            encoding="utf-8",
        )
        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.CONFIG_DIR", str(config_dir))
        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.SKILLS_DIR", str(skills_dir))
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: FakeStorage())

        result = asyncio.run(sync_official_skills_to_obs())
        assert result == {"added": 0, "updated": 0, "skipped": 0}, result

    def test_upload_exception_continues(self, skill_env, monkeypatch):
        class _BrokenStorage(FakeStorage):
            def save_bytes(self, key, data):
                raise RuntimeError("OBS simulated failure")

        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _BrokenStorage())

        zip_calls = []
        monkeypatch.setattr("src.domains.runtime.storage.zip_cache_put",
                            lambda object_key, data, content_hash="": zip_calls.append((object_key, data, content_hash)))
        mem_calls = []
        monkeypatch.setattr("src.domains.runtime.storage.mem_cache_invalidate",
                            lambda skill_name: mem_calls.append(skill_name))

        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_content_hash",
            lambda skill_name, scope="official": (1, "old-hash", ""),
        )
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.update_skill_content_hash",
            lambda skill_id, content_hash, file_path="": True,
        )

        result = asyncio.run(sync_official_skills_to_obs())

        assert result == {"added": 0, "updated": 0, "skipped": 0}, result
        assert len(zip_calls) == 0, f"zip_cache_put should not be called on upload failure: {zip_calls}"
        assert len(mem_calls) == 0, f"mem_cache_invalidate should not be called on upload failure: {mem_calls}"

    def test_new_skill_added_count(self, skill_env, monkeypatch):
        fake = FakeStorage()
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
        monkeypatch.setattr("src.domains.runtime.storage.zip_cache_put", lambda object_key, data, content_hash="", skill_id=0: None)
        monkeypatch.setattr("src.domains.runtime.storage.mem_cache_invalidate", lambda skill_name: None)

        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_content_hash",
            lambda skill_name, scope="official": (0, "", ""),
        )
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.update_skill_content_hash",
            lambda skill_id, content_hash, file_path="": True,
        )

        result = asyncio.run(sync_official_skills_to_obs())

        assert result["added"] == 1, f"expected added=1, got {result}"
        assert result["updated"] == 0, result
        assert result["skipped"] == 0, result
        assert len(fake.objects) == 1, "OBS should have 1 uploaded object"

    def test_file_path_synced_count(self, skill_env, monkeypatch):
        fake = FakeStorage()
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
        monkeypatch.setattr("src.domains.runtime.storage.zip_cache_put", lambda object_key, data, content_hash="", skill_id=0: None)
        monkeypatch.setattr("src.domains.runtime.storage.mem_cache_invalidate", lambda skill_name: None)

        real_hash = _compute_skill_hash(skill_env["skill_dir"])
        assert real_hash, "skill hash should not be empty"

        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_content_hash",
            lambda skill_name, scope="official": (1, real_hash, ""),
        )
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.update_skill_content_hash",
            lambda skill_id, content_hash, file_path="": True,
        )

        result = asyncio.run(sync_official_skills_to_obs())

        assert result["updated"] == 1, f"expected updated=1 (file_path synced), got {result}"
        assert result["added"] == 0, result
        assert result["skipped"] == 0, result
        assert len(fake.objects) == 1, "OBS should have 1 uploaded object"

    def test_skill_resolved_via_fallback_path(self, tmp_path, monkeypatch):
        skills_dir = tmp_path / "skills"
        config_dir = tmp_path / "configs"
        fallback_dir = tmp_path / "fallback" / "regression-test-skill"
        skills_dir.mkdir()
        config_dir.mkdir()
        fallback_dir.mkdir(parents=True)
        (fallback_dir / "SKILL.md").write_text(
            "---\nname: regression-test-skill\n---\n## 场景\nfallback\n", encoding="utf-8")

        skill_name = "regression-test-skill"
        (config_dir / "skill-description.json").write_text(
            json.dumps({skill_name: {"path": skill_name, "agent_type": "chat"}}, ensure_ascii=False),
            encoding="utf-8")

        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.CONFIG_DIR", str(config_dir))
        monkeypatch.setattr("src.domains.runtime.storage.skill_sync.SKILLS_DIR", str(skills_dir))
        monkeypatch.setattr(
            "src.domains.runtime.storage.skill_sync.resolve_official_skill_path",
            lambda name: str(fallback_dir / "SKILL.md") if name == skill_name else "",
        )

        fake = FakeStorage()
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
        monkeypatch.setattr("src.domains.runtime.storage.zip_cache_put", lambda object_key, data, content_hash="", skill_id=0: None)
        monkeypatch.setattr("src.domains.runtime.storage.mem_cache_invalidate", lambda skill_name: None)
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_content_hash",
            lambda skill_name, scope="official": (0, "", ""),
        )
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.update_skill_content_hash",
            lambda skill_id, content_hash, file_path="": True,
        )

        result = asyncio.run(sync_official_skills_to_obs())

        assert result["added"] == 1, f"expected added=1, got {result}"
        assert len(fake.objects) == 1, "OBS should have 1 uploaded object"




from src.domains.runtime.storage import (
    skill_md_content, mem_cache_put, mem_cache_get, mem_cache_get_with_hash,
    mem_cache_invalidate, zip_cache_put, zip_cache_get, zip_cache_get_with_hash,
    zip_cache_invalidate, reset_storage, _mem_cache,
)


def _make_skill_zip_v1(skill_name: str) -> bytes:
    import io as _io, zipfile as _zipfile
    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w", _zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{skill_name}/SKILL.md", "# v1 content\nold skill md")
    return buf.getvalue()


def _make_skill_zip_v2(skill_name: str) -> bytes:
    import io as _io, zipfile as _zipfile
    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w", _zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{skill_name}/SKILL.md", "# v2 content\nnew skill md with updated content")
    return buf.getvalue()


class TestMemCacheHash:

    def test_put_get_with_hash(self):
        mem_cache_invalidate("test-hash-skill")
        mem_cache_put("test-hash-skill", "content v1", "hash-v1")
        result = mem_cache_get_with_hash("test-hash-skill")
        assert result is not None
        content, cached_hash = result[0], result[1]
        assert content == "content v1"
        assert cached_hash == "hash-v1"

    def test_put_without_hash_backward_compat(self):
        mem_cache_invalidate("test-no-hash-skill")
        mem_cache_put("test-no-hash-skill", "content no hash")
        assert mem_cache_get("test-no-hash-skill") == "content no hash"
        result = mem_cache_get_with_hash("test-no-hash-skill")
        assert result is not None
        assert result[0] == "content no hash"
        assert result[1] == ""

    def test_invalidate_clears_hash(self):
        mem_cache_put("test-invalidate-skill", "content", "hash-abc")
        mem_cache_invalidate("test-invalidate-skill")
        assert mem_cache_get("test-invalidate-skill") is None
        assert mem_cache_get_with_hash("test-invalidate-skill") is None


class TestZipCacheHash:

    def test_put_get_with_hash(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_DIR", str(tmp_path / "zips"))
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_INDEX", str(tmp_path / "zips" / "index.json"))
        from src.domains.runtime.storage import skill_key
        k = skill_key("custom", "123", "hash-test-skill")
        zip_cache_put(k, b"zip-data-v1", "content-hash-v1")
        result = zip_cache_get_with_hash(k)
        assert result is not None
        data, cached_hash = result[0], result[1]
        assert data == b"zip-data-v1"
        assert cached_hash == "content-hash-v1"

    def test_put_without_hash_backward_compat(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_DIR", str(tmp_path / "zips"))
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_INDEX", str(tmp_path / "zips" / "index.json"))
        from src.domains.runtime.storage import skill_key
        k = skill_key("custom", "123", "no-hash-skill")
        zip_cache_put(k, b"zip-data")
        assert zip_cache_get(k) == b"zip-data"
        result = zip_cache_get_with_hash(k)
        assert result is not None
        assert result[0] == b"zip-data"
        assert result[1] == ""

    def test_overwrite_updates_hash(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_DIR", str(tmp_path / "zips"))
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_INDEX", str(tmp_path / "zips" / "index.json"))
        from src.domains.runtime.storage import skill_key
        k = skill_key("custom", "123", "overwrite-skill")
        zip_cache_put(k, b"v1-data", "hash-v1")
        zip_cache_put(k, b"v2-data", "hash-v2")
        result = zip_cache_get_with_hash(k)
        assert result is not None
        assert result[0] == b"v2-data"
        assert result[1] == "hash-v2"


class TestSkillMdContentHashVerification:

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_DIR", str(tmp_path / "zips"))
        monkeypatch.setattr("src.domains.runtime.storage.ZIP_CACHE_INDEX", str(tmp_path / "zips" / "index.json"))
        from src.domains.runtime.storage import skill_key as _sk
        _okey = _sk("official", "", "hash-verify-skill")
        mem_cache_invalidate(_okey)
        reset_storage()
        yield
        mem_cache_invalidate(_okey)

    def test_hash_match_returns_cached_fast_path(self, monkeypatch):
        skill_name = "hash-verify-skill"
        from src.domains.runtime.storage import skill_key
        object_key = skill_key("official", "", skill_name)

        mem_cache_put(object_key, "cached content", "hash-v1")
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_hash_by_key",
            lambda sn, scope="official", owner_id="": (1, "hash-v1", "file_path", 1),
        )
        class _NoCallStorage:
            def read_bytes(self, key):
                raise AssertionError("OBS read_bytes should NOT be called on hash match (fast path)")
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _NoCallStorage())

        result = skill_md_content(object_key, skill_name)
        assert result == "cached content"

    def test_hash_mismatch_invalidates_and_refetches(self, monkeypatch):
        skill_name = "hash-verify-skill"
        from src.domains.runtime.storage import skill_key
        object_key = skill_key("official", "", skill_name)

        mem_cache_put(object_key, "old content", "hash-old")
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_hash_by_key",
            lambda sn, scope="official", owner_id="": (1, "hash-new", "file_path", 1),
        )

        new_zip = _make_skill_zip_v2(skill_name)
        class _RefetchStorage:
            def read_bytes(self, key):
                return new_zip
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _RefetchStorage())

        result = skill_md_content(object_key, skill_name)
        assert "new skill md with updated content" in result, f"expected new content, got: {result}"
        mem_result = mem_cache_get_with_hash(object_key)
        assert mem_result is not None
        assert mem_result[1] == "hash-new"

    def test_zip_cache_hash_mismatch_refetches(self, monkeypatch):
        skill_name = "hash-verify-skill"
        from src.domains.runtime.storage import skill_key
        object_key = skill_key("official", "", skill_name)

        mem_cache_invalidate(object_key)
        old_zip = _make_skill_zip_v1(skill_name)
        zip_cache_put(object_key, old_zip, "hash-old")
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_hash_by_key",
            lambda sn, scope="official", owner_id="": (1, "hash-new", "file_path", 1),
        )

        new_zip = _make_skill_zip_v2(skill_name)
        class _RefetchStorage:
            def read_bytes(self, key):
                return new_zip
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _RefetchStorage())

        result = skill_md_content(object_key, skill_name)
        assert "new skill md with updated content" in result, f"expected new content, got: {result}"

    def test_zip_cache_hash_match_uses_cache(self, monkeypatch):
        skill_name = "hash-verify-skill"
        from src.domains.runtime.storage import skill_key
        object_key = skill_key("official", "", skill_name)

        mem_cache_invalidate(object_key)
        zip_data = _make_skill_zip_v1(skill_name)
        zip_cache_put(object_key, zip_data, "hash-v1")
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_hash_by_key",
            lambda sn, scope="official", owner_id="": (1, "hash-v1", "file_path", 1),
        )
        class _NoCallStorage:
            def read_bytes(self, key):
                raise AssertionError("OBS should NOT be called on zip cache hash match")
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _NoCallStorage())

        result = skill_md_content(object_key, skill_name)
        assert "old skill md" in result, f"expected cached content, got: {result}"

    def test_no_hash_in_cache_skip_verification(self, monkeypatch):
        skill_name = "hash-verify-skill"
        from src.domains.runtime.storage import skill_key
        object_key = skill_key("official", "", skill_name)

        mem_cache_put(object_key, "legacy cached content")
        class _NoCallStorage:
            def read_bytes(self, key):
                raise AssertionError("OBS should NOT be called when cache has no hash (backward compat)")
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _NoCallStorage())

        result = skill_md_content(object_key, skill_name)
        assert result == "legacy cached content"

    def test_db_hash_empty_skip_verification(self, monkeypatch):
        skill_name = "hash-verify-skill"
        from src.domains.runtime.storage import skill_key
        object_key = skill_key("official", "", skill_name)

        mem_cache_put(object_key, "cached content", "some-hash")
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_hash_by_key",
            lambda sn, scope="official", owner_id="": (0, "", ""),
        )
        class _NoCallStorage:
            def read_bytes(self, key):
                raise AssertionError("OBS should NOT be called when DB hash is empty")
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _NoCallStorage())

        result = skill_md_content(object_key, skill_name)
        assert result == "cached content"

    def test_refetch_updates_cache_with_db_hash(self, monkeypatch):
        skill_name = "hash-verify-skill"
        from src.domains.runtime.storage import skill_key
        object_key = skill_key("official", "", skill_name)

        mem_cache_invalidate(object_key)
        zip_cache_invalidate(object_key)
        monkeypatch.setattr(
            "src.domains.mgmt.user.db.get_skill_hash_by_key",
            lambda sn, scope="official", owner_id="": (1, "db-hash-abc", "file_path", 1),
        )

        new_zip = _make_skill_zip_v2(skill_name)
        class _RefetchStorage:
            def read_bytes(self, key):
                return new_zip
        monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _RefetchStorage())

        result = skill_md_content(object_key, skill_name)
        assert "new skill md" in result

        zip_result = zip_cache_get_with_hash(object_key)
        assert zip_result is not None
        assert zip_result[1] == "db-hash-abc", f"zip cache should have DB hash, got: {zip_result[1]}"

        mem_result = mem_cache_get_with_hash(object_key)
        assert mem_result is not None
        assert mem_result[1] == "db-hash-abc", f"mem cache should have DB hash, got: {mem_result[1]}"
