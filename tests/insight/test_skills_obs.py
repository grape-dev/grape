
import io

import os

import sys

import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest

import sys as _sys

_is_win = _sys.platform == "win32"

from fastapi.testclient import TestClient

from src.api.main import app

from src.domains.mgmt.user import db as user_db

from src.domains.mgmt.auth import grape_account_db

from src.kernel.session_manager import db, db_lock

from src.domains.runtime.storage import StorageBackend

def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))

client = TestClient(app)

_uid = None

_headers = {}

def setup_module():
    global _uid, _headers
    from src.api.db_setup import init_database
    init_database()
    import uuid as _uuid
    from src.domains.mgmt.auth.grape_account_db import create_grape_account, get_grape_account_by_username
    _uname = f"test_obs_{_uuid.uuid4().hex[:8]}"
    _uid = create_grape_account(_uname, "", "test123") or get_grape_account_by_username(_uname)
    if not _uid:
        raise RuntimeError(f"create_grape_account({_uname}) failed")
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version as _get_tv
    _token = create_access_token(_uid["id"], _uid["username"], _get_tv(_uid["id"]))
    _headers = {"Authorization": f"Bearer {_token}"}

def teardown_module():
    with db_lock:
        db.execute("DELETE FROM skill WHERE owner_id IN (?, ?)",
                   (str(_uid["id"]), "testobs/repo1"))
        db.commit()

class FakeStorage(StorageBackend):

    def __init__(self):
        self.objects = {}
        self.copied = []
        self.deleted = []
        self.default_expires = 300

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

@pytest.fixture(autouse=True)
def _obs_env(monkeypatch):
    fake = FakeStorage()
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    from src.domains.runtime.storage import reset_storage
    reset_storage()
    with db_lock:
        db.execute("DELETE FROM skill WHERE skill_name LIKE 'obs-test%'")
        db.commit()
    yield fake

def _make_skill_zip(skill_name: str, with_script: bool = False, binary_extra: str = "",
                    version: "str | None" = "1.0.0", mjs_script: bool = False,
                    description: "str | None" = None) -> bytes:
    version_line = "" if version is None else f"version: {version}\n"
    desc = description if description is not None else "obs test skill"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{skill_name}/SKILL.md",
                    f"---\nname: {skill_name}\n{version_line}description: {desc}\n---\n\n## 场景\n测试技能")
        zf.writestr(f"{skill_name}/references/design.md", "# Design\n参考文档")
        if with_script:
            _info = zipfile.ZipInfo(f"{skill_name}/scripts/run_code.py")
            _info.external_attr = 0o755 << 16
            zf.writestr(_info, "#!/usr/bin/env python3\nprint('ok')\n")
        if mjs_script:
            _info = zipfile.ZipInfo(f"{skill_name}/scripts/analyze.mjs")
            _info.external_attr = 0o755 << 16
            zf.writestr(_info, "import fs from 'node:fs';\nexport default () => {};\n")
        if binary_extra:
            zf.writestr(f"{skill_name}/{binary_extra}", b"\x7fELF\x02\x01\x01\x00evil")
    return buf.getvalue()

def _skill_id(skill_name, scope="user"):
    import sqlite3 as _sq
    dbp = os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
    conn = _sq.connect(dbp)
    try:
        row = conn.execute(
            "SELECT id FROM skill WHERE skill_name=? AND scope=? ORDER BY id LIMIT 1",
            (skill_name, scope)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()

def _ensure_official_build_debug():
    if _skill_id("build-debug", "official"):
        return
    import sqlite3 as _sq
    dbp = os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
    conn = _sq.connect(dbp)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO skill (skill_name, display_name, description, agent_type, skill_path, scope, owner_id, is_active) "
            "VALUES ('build-debug','build-debug','官方调试技能','chat','build-debug','official','',1)")
        conn.commit()
    finally:
        conn.close()

class TestSkillsObs:
    @pytest.fixture(autouse=True)
    def _restore_clean_session_manager(self):
        import importlib as _il
        import sys as _sys

        def _restore():
            for _n in ("src.kernel.session_manager", "session_manager"):
                _sys.modules.pop(_n, None)
            try:
                _il.import_module("src.kernel.session_manager")
            except Exception:
                pass

        _restore()
        yield
        _restore()

    def test_upload_obs_creates_object_and_version(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-test-upload")
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-test-upload.zip", zip_bytes)},
                        data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r.status_code == 200, r.text

        with db_lock:
            row = db.execute(
                "SELECT file_path FROM skill WHERE skill_name='obs-test-upload' AND scope='user'").fetchone()
        assert row, "DB 记录缺失"
        object_key = row[0]
        assert "/skills/custom/" in object_key and object_key.endswith("/obs-test-upload.zip")
        assert object_key in _obs_env.objects
        with zipfile.ZipFile(io.BytesIO(_obs_env.objects[object_key])) as zf:
            assert "obs-test-upload/SKILL.md" in zf.namelist()
        n_objects_after_first = len(_obs_env.objects)

        zip_bytes2 = _make_skill_zip("obs-test-upload", version="1.0.1")
        r2 = client.post("/api/skills/upload",
                         files={"file": ("obs-test-upload.zip", zip_bytes2)},
                         data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r2.status_code == 200, r2.text
        with db_lock:
            row2 = db.execute(
                "SELECT file_path FROM skill WHERE skill_name='obs-test-upload' AND scope='user'").fetchone()
        assert row2[0] == object_key, "重复上传应覆盖同一固定 key"
        assert len(_obs_env.objects) == n_objects_after_first, "覆盖不产生新对象"

    def test_upload_without_summary_derives_from_description(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-no-summary", version="1.0.0")
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-no-summary.zip", zip_bytes)},
                        data={"agent_type": "chat"}, headers=_headers)
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.execute(
                "SELECT summary FROM skill WHERE skill_name='obs-no-summary' AND scope='user'"
            ).fetchone()
        assert row and row[0] == "obs test skill", row

        r2 = client.post("/api/skills/upload",
                         files={"file": ("obs-empty-summary.zip",
                                         _make_skill_zip("obs-empty-summary", version="1.0.0"))},
                         data={"agent_type": "chat", "summary": "   "}, headers=_headers)
        assert r2.status_code == 400, r2.text

    def test_upload_obs_rejects_binary_executables(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-test-script", binary_extra="scripts/libevil.so")
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-test-script.zip", zip_bytes)},
                        data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r.status_code == 400
        errs = r.json()["detail"].get("errors") or []
        assert any("可执行文件" in e for e in errs), r.text

    @pytest.mark.skipif(_is_win, reason="POSIX-only: 权限位 0755 在 Windows 解压重打包链路不保持")
    def test_upload_obs_allows_text_scripts(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-script-ok", with_script=True)
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-script-ok.zip", zip_bytes)},
                        data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.execute(
                "SELECT file_path FROM skill WHERE skill_name='obs-script-ok' AND scope='user'").fetchone()
        assert row and row[0]
        from src.domains.runtime.storage import get_skill_zip_bytes
        zdata = get_skill_zip_bytes(row[0])
        import io as _io, zipfile as _zf
        with _zf.ZipFile(_io.BytesIO(zdata)) as zf:
            names = zf.namelist()
        assert any("scripts/run_code.py" in n for n in names), names
        import io as _io2, zipfile as _zf2
        with _zf2.ZipFile(_io2.BytesIO(zdata)) as zf2:
            target = next(i for i in zf2.infolist() if "run_code.py" in i.filename)
            assert (target.external_attr >> 16) == 0o755, oct(target.external_attr >> 16)

    def test_detail_is_obs_field(self, _obs_env):
        _ensure_official_build_debug()
        sid = _skill_id("build-debug", "official")
        assert sid, "build-debug 官方技能应存在"
        r = client.get(f"/api/skills/by-id/{sid}", headers=_headers)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "is_obs" in d, d
        assert d["is_obs"] is False, d

    def test_download_obs_returns_temp_url(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-test-dl")
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-test-dl.zip", zip_bytes)},
                        data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r.status_code == 200, r.text
        sid = _skill_id("obs-test-dl")
        assert sid, "上传后应查到技能 id"
        r = client.get(f"/api/skills/by-id/{sid}/download", headers=_headers)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("url", "").startswith("https://"), d
        assert d.get("expires_in", 0) > 0, d
        assert "/obs-test-dl/" in d["url"], d["url"]

    def test_download_official_rejected(self, _obs_env):
        _ensure_official_build_debug()
        sid = _skill_id("build-debug", "official")
        assert sid, "build-debug 官方技能应存在"
        r = client.get(f"/api/skills/by-id/{sid}/download", headers=_headers)
        assert r.status_code == 400, r.text
        assert "官方技能" in r.json()["detail"]["message"]

    def test_detail_obs_returns_content_and_zip_url(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-test-detail")
        client.post("/api/skills/upload",
                    files={"file": ("obs-test-detail.zip", zip_bytes)},
                    data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        sid = _skill_id("obs-test-detail")
        assert sid, "上传后应查到技能 id"
        r = client.get(f"/api/skills/by-id/{sid}", headers=_headers)
        assert r.status_code == 200
        data = r.json()
        assert "## 场景" in data["content"]
        assert data["zip_url"].startswith("https://obs.test/")
        assert data["id"] == sid

    def test_convert_obs_copies_object(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-test-convert")
        client.post("/api/skills/upload",
                    files={"file": ("obs-test-convert.zip", zip_bytes)},
                    data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        r = client.post("/api/skills/convert",
                        json={"skill_name": "obs-test-convert", "repo": "testobs/repo1"},
                        headers=_headers)
        assert r.status_code == 200, r.text
        assert len(_obs_env.copied) == 1
        src, dst = _obs_env.copied[0]
        assert "/skills/custom/" in src and "/skills/repo/gitcode/testobs/repo1/" in dst
        assert dst in _obs_env.objects
        data = r.json()
        with db_lock:
            row = db.execute(
                "SELECT id, file_path FROM skill WHERE skill_name='obs-test-convert' AND scope='repo' AND owner_id='gitcode:testobs/repo1'").fetchone()
        assert row and row[1] == dst, f"repo 记录 file_path 应为目标固定 key, got {row}"
        assert row[0] and data.get("skill_id") == row[0], (
            f"convert 响应 skill_id 应为新建 repo 行 id, got {data.get('skill_id')!r} vs {row[0]!r}")

    def test_delete_obs_removes_object(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-test-delete")
        client.post("/api/skills/upload",
                    files={"file": ("obs-test-delete.zip", zip_bytes)},
                    data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        client.post("/api/skills/upload",
                    files={"file": ("obs-test-delete.zip", zip_bytes)},
                    data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        with db_lock:
            keys = db.execute(
                "SELECT file_path FROM skill WHERE skill_name='obs-test-delete' AND scope='user'").fetchall()
        assert len(keys) == 1
        _sid = conn_db_id = None
        with db_lock:
            _sid = db.execute("SELECT id FROM skill WHERE skill_name='obs-test-delete' AND scope='user'").fetchone()[0]
        r = client.delete(f"/api/skills/by-id/{_sid}?scope=user", headers=_headers)
        assert r.status_code == 200, r.text
        assert len(_obs_env.deleted) == 1, f"deleted={_obs_env.deleted}"
        assert _obs_env.deleted[0] == keys[0][0], f"deleted={_obs_env.deleted}"
        with db_lock:
            row = db.execute("SELECT COUNT(*) FROM skill WHERE skill_name='obs-test-delete' AND scope='user'").fetchone()
        assert row[0] == 0

    def test_template_obs_returns_url(self, _obs_env, tmp_path, monkeypatch):
        _tdir = tmp_path / "_template"
        _tdir.mkdir(parents=True)
        (_tdir / "SKILL.md").write_text("---\nname: tpl\n---\ntest", encoding="utf-8")
        monkeypatch.setattr("src.kernel.config.SKILLS_DIR", str(tmp_path))
        r = client.get("/api/skills/template", headers=_headers)
        assert r.status_code == 200
        data = r.json()
        assert data["url"].startswith("https://obs.test/")
        assert data["expires_in"] == 300


    def _upload_user(self, skill_name, version):
        zip_bytes = _make_skill_zip(skill_name, version=version)
        return client.post("/api/skills/upload",
                           files={"file": (f"{skill_name}.zip", zip_bytes)},
                           data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)

    def test_upload_version_single_segment_user_scope(self, _obs_env):
        r = self._upload_user("obs-test-ver-1", "1")
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.execute(
                "SELECT file_path FROM skill WHERE skill_name='obs-test-ver-1' AND scope='user'").fetchone()
        assert row and row[0], "DB 记录缺失"

    def test_upload_version_single_segment_repo_scope(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-test-ver-repo", version="1")
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-test-ver-repo.zip", zip_bytes)},
                        data={"agent_type": "chat", "scope": "repo", "repo": "testobs/repo1", "summary": "测试摘要"},
                        headers=_headers)
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.execute(
                "SELECT file_path FROM skill WHERE skill_name='obs-test-ver-repo' AND scope='repo'").fetchone()
        assert row and row[0], "DB 记录缺失"

    @pytest.mark.parametrize("version", ["1", "1.2", "1.2.3", "v1.2.3", "v1.2", "v1"])
    def test_upload_version_valid_formats(self, _obs_env, version):
        r = self._upload_user("obs-test-ver-ok", version)
        assert r.status_code == 200, f"version={version} 应通过: {r.text}"

    def test_upload_version_missing_defaults(self, _obs_env):
        r = self._upload_user("obs-test-ver-miss", None)
        assert r.status_code == 200, r.text

    @pytest.mark.parametrize("version", ["abc", "1.2.3.4", "1.x", "x1", "1..2"])
    def test_upload_version_invalid_formats_rejected(self, _obs_env, version):
        r = self._upload_user("obs-test-ver-bad", version)
        assert r.status_code == 400, f"version={version} 应被拒绝"
        errs = r.json()["detail"].get("errors") or []
        assert any("version" in e for e in errs), f"version={version} errors 应含 version 提示: {errs}"


    def test_upload_obs_allows_mjs_script(self, _obs_env):
        zip_bytes = _make_skill_zip("obs-mjs-ok", mjs_script=True)
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-mjs-ok.zip", zip_bytes)},
                        data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.execute(
                "SELECT file_path FROM skill WHERE skill_name='obs-mjs-ok' AND scope='user'").fetchone()
        assert row and row[0], "DB 记录缺失"
        from src.domains.runtime.storage import get_skill_zip_bytes
        import io as _io, zipfile as _zf
        zdata = get_skill_zip_bytes(row[0])
        with _zf.ZipFile(_io.BytesIO(zdata)) as zf:
            names = zf.namelist()
        assert any("scripts/analyze.mjs" in n for n in names), names
        with _zf.ZipFile(_io.BytesIO(zdata)) as zf2:
            target = next(i for i in zf2.infolist() if "analyze.mjs" in i.filename)
            assert (target.external_attr >> 16) == 0o755, oct(target.external_attr >> 16)

    @pytest.mark.parametrize("desc_len", [500, 2048])
    def test_upload_description_within_limit(self, _obs_env, desc_len):
        desc = "a" * desc_len
        zip_bytes = _make_skill_zip(f"obs-desc-{desc_len}", description=desc)
        r = client.post("/api/skills/upload",
                        files={"file": (f"obs-desc-{desc_len}.zip", zip_bytes)},
                        data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r.status_code == 200, f"desc_len={desc_len} 应通过: {r.text}"

    def test_upload_description_exceeds_limit(self, _obs_env):
        desc = "a" * 2049
        zip_bytes = _make_skill_zip("obs-desc-over", description=desc)
        r = client.post("/api/skills/upload",
                        files={"file": ("obs-desc-over.zip", zip_bytes)},
                        data={"agent_type": "chat", "summary": "测试摘要"}, headers=_headers)
        assert r.status_code == 400, r.text
        errs = r.json()["detail"].get("errors") or []
        assert any("2048" in e for e in errs), f"errors 应含 2048 提示: {errs}"

from src.domains.mgmt.auth import grape_account_db

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db")
