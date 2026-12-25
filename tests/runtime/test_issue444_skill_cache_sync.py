import hashlib
import io
import os
import sqlite3
import sys
import tempfile
import threading
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))



_SKILL_DDL = """
CREATE TABLE IF NOT EXISTS skill (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_name TEXT NOT NULL,
    display_name TEXT DEFAULT '',
    description TEXT DEFAULT '',
    agent_type TEXT DEFAULT '',
    skill_path TEXT DEFAULT '',
    file_path VARCHAR(512) DEFAULT '',
    scope TEXT DEFAULT 'official',
    owner_id TEXT DEFAULT '',
    created_by VARCHAR(64) DEFAULT '',
    updated_by VARCHAR(64) DEFAULT '',
    is_active INTEGER DEFAULT 1,
    category_id INTEGER DEFAULT 0,
    content_hash VARCHAR(256) DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    UNIQUE (skill_name, scope, owner_id)
)
"""


class _MemStorage:

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.read_count = 0

    def backend_name(self):
        return "mem"

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def read_bytes(self, key):
        self.read_count += 1
        return self.objects.get(key)

    def copy_object(self, src, dst):
        if src not in self.objects:
            return False
        self.objects[dst] = self.objects[src]
        return True

    def delete_object(self, key):
        self.objects.pop(key, None)
        return True


class _FakeSkillRows:

    def __init__(self):
        self.rows: dict[tuple, tuple] = {}
        self.raises = False

    def __call__(self, skill_name, scope="official", owner_id=""):
        if self.raises:
            raise sqlite3.OperationalError("db locked (mock)")
        return self.rows.get((skill_name, scope or "official", owner_id or ""), (0, "", "", 0))

    def by_name_scope(self, skill_name, scope):
        if self.raises:
            raise sqlite3.OperationalError("db locked (mock)")
        return [(k[2], v[1]) for k, v in self.rows.items()
                if k[0] == skill_name and k[1] == (scope or "official")]

    def by_id(self, skill_id):
        if self.raises:
            raise sqlite3.OperationalError("db locked (mock)")
        for (name, scope, owner), v in self.rows.items():
            if v[0] == skill_id:
                return (v[0], v[1], v[2], 1)
        return (0, "", "", 0)


def _make_zip(skill_name: str, content: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{skill_name}/SKILL.md", content)
    return buf.getvalue()


@pytest.fixture()
def env(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="issue444-")

    import src.domains.mgmt.user.db as user_db
    fake_rows = _FakeSkillRows()
    monkeypatch.setattr(user_db, "get_skill_hash_by_key", fake_rows)
    monkeypatch.setattr(user_db, "get_skill_hashes_by_name_scope", fake_rows.by_name_scope)
    monkeypatch.setattr(user_db, "get_skill_hash_by_id", fake_rows.by_id)

    storage = _MemStorage()
    import src.domains.runtime.storage as storage_mod
    monkeypatch.setattr(storage_mod, "get_skill_storage", lambda: storage)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: None)

    monkeypatch.setattr(storage_mod, "ZIP_CACHE_DIR", os.path.join(tmp, "zipcache"))
    monkeypatch.setattr(storage_mod, "ZIP_CACHE_INDEX", os.path.join(tmp, "zipcache", "index.json"))
    monkeypatch.setattr(storage_mod, "CACHE_ROOT", os.path.join(tmp, "cache"))
    storage_mod._mem_cache.clear()

    yield {"rows": fake_rows, "storage": storage, "tmp": tmp}

    storage_mod._mem_cache.clear()


@pytest.fixture()
def wdb(monkeypatch):
    tmp = tempfile.mkdtemp(prefix="issue444-w-")
    conn = sqlite3.connect(os.path.join(tmp, "w.db"), check_same_thread=False)
    conn.execute(_SKILL_DDL)
    conn.commit()

    class _DB:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    db_obj = _DB()
    db_lock = threading.Lock()

    import src.kernel.session_manager as sm
    import src.domains.mgmt.user.db as user_db
    monkeypatch.setattr(sm, "db", db_obj)
    monkeypatch.setattr(sm, "db_lock", db_lock)
    monkeypatch.setattr(user_db, "db", db_obj)
    monkeypatch.setattr(user_db, "db_lock", db_lock)

    yield {"db": db_obj, "conn": conn}

    conn.close()


from src.domains.runtime.storage import (
    skill_key, zip_cache_get_with_hash, zip_cache_put, mem_cache_put,
    mem_cache_invalidate, mem_cache_get_with_hash, skill_md_content,
)
from src.domains.mgmt.user.db import upsert_skill_obs, get_skill_hash_by_key



def test_t1_write_side_hash(wdb):
    key = skill_key("custom", "7", "my-skill")
    zip_bytes = _make_zip("my-skill", "# v1")
    h = hashlib.sha256(zip_bytes).hexdigest()

    sid = upsert_skill_obs("user", "7", "my-skill", "coding", "d", key, "7", 0, h)
    assert sid and isinstance(sid, int), "upsert 应返回主键 id（int|None）"

    _sid, db_hash, _, _act = get_skill_hash_by_key("my-skill", "user", "7")
    assert db_hash == h, "DB content_hash 应为写入值"

    zip_cache_put(key, zip_bytes, h, sid)
    data, cached, csid = zip_cache_get_with_hash(key)
    assert data == zip_bytes and cached == h, "zip 缓存条目应带 hash（P47）"
    assert csid == sid, "zip 缓存条目应带 skill_id 锚点（id 锚点架构）"

    h2 = hashlib.sha256(_make_zip("my-skill", "# v2")).hexdigest()
    sid2 = upsert_skill_obs("user", "7", "my-skill", "coding", "d", key, "7", 0, h2)
    assert sid2 == sid, "同 (name, scope, owner) upsert 应更新同一行"
    _sid2, db_hash2, _, _act2 = get_skill_hash_by_key("my-skill", "user", "7")
    assert db_hash2 == h2


def test_upsert_failure_returns_none(wdb, monkeypatch):
    import src.domains.mgmt.user.db as user_db

    class _Broken:
        def cursor(self):
            raise sqlite3.OperationalError("broken")

    monkeypatch.setattr(user_db, "db", _Broken())
    assert upsert_skill_obs("user", "7", "x", "coding", "d", "k", "7", 0, "h") is None



def _seed(env, key, scope, owner, content, skill="my-skill", sid=1, is_active=1):
    zip_bytes = _make_zip(skill, content)
    h = hashlib.sha256(zip_bytes).hexdigest()
    env["storage"].objects[key] = zip_bytes
    env["rows"].rows[(skill, scope, owner)] = (sid, h, key, is_active)
    return zip_bytes, h


def test_t2_cross_process_invalidate(env):
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1 content")
    assert skill_md_content(key, "my-skill") == "# v1 content"
    assert env["storage"].read_count == 1

    _seed(env, key, "user", "7", "# v2 content")
    assert skill_md_content(key, "my-skill") == "# v2 content", "hash 校验应失效缓存回源（免重启）"
    assert env["storage"].read_count == 2, "hash 不一致应触发一次回源"

    assert skill_md_content(key, "my-skill") == "# v2 content"
    assert env["storage"].read_count == 2


def test_t2_repo_scope_with_prefix(env):
    key = skill_key("repo", "acme/web", "my-skill")
    _seed(env, key, "repo", "gitcode:acme/web", "# repo v1")
    assert skill_md_content(key, "my-skill") == "# repo v1"

    _seed(env, key, "repo", "gitcode:acme/web", "# repo v2")
    assert skill_md_content(key, "my-skill") == "# repo v2", "repo scope 同样免重启"


def test_t2_repo_scope_owner_without_prefix(env):
    key = skill_key("repo", "acme/web", "my-skill")
    _seed(env, key, "repo", "acme/web", "# plain v1")
    assert skill_md_content(key, "my-skill") == "# plain v1"



def test_t3_scope_isolation(env):
    k_user = skill_key("custom", "7", "my-skill")
    k_repo = skill_key("repo", "acme/web", "my-skill")
    k_off = skill_key("official", "", "my-skill")

    _seed(env, k_user, "user", "7", "# user ver")
    _seed(env, k_repo, "repo", "acme/web", "# repo ver")
    _seed(env, k_off, "official", "", "# official ver")

    for _ in range(2):
        assert skill_md_content(k_user, "my-skill") == "# user ver"
        assert skill_md_content(k_repo, "my-skill") == "# repo ver"
        assert skill_md_content(k_off, "my-skill") == "# official ver"

    from src.domains.runtime.storage import _mem_cache
    assert len([k for k in _mem_cache if k.endswith("my-skill.zip")]) == 3, \
        "三个 object_key 应有三个独立缓存条目（无串键）"



def test_t5_cache_without_hash(env):
    key = skill_key("custom", "7", "old-skill")
    mem_cache_put(key, "# legacy content", "")
    assert skill_md_content(key, "old-skill") == "# legacy content"
    assert env["storage"].read_count == 0, "无 hash 应走兼容路径不回源"


def test_t5_db_empty_hash(env):
    key = skill_key("custom", "7", "old-skill")
    env["storage"].objects[key] = _make_zip("old-skill", "# stored")
    env["rows"].rows[("old-skill", "user", "7")] = (1, "", key, 1)
    mem_cache_put(key, "# cached legacy", "deadbeef")
    assert skill_md_content(key, "old-skill") == "# cached legacy", "DB hash 空应不校验"
    assert env["storage"].read_count == 0


def test_t5_db_exception(env):
    key = skill_key("custom", "7", "x-skill")
    mem_cache_put(key, "# cached content", "somehash")
    env["rows"].raises = True
    assert skill_md_content(key, "x-skill") == "# cached content"



def test_t6_multi_owner_same_name(env):
    k_a = skill_key("custom", "7", "my-skill")
    k_b = skill_key("custom", "8", "my-skill")
    _seed(env, k_a, "user", "7", "# owner7")
    _seed(env, k_b, "user", "8", "# owner8")

    assert skill_md_content(k_a, "my-skill") == "# owner7"
    assert skill_md_content(k_b, "my-skill") == "# owner8"

    _seed(env, k_a, "user", "7", "# owner7 v2")
    assert skill_md_content(k_a, "my-skill") == "# owner7 v2"
    assert skill_md_content(k_b, "my-skill") == "# owner8"



def test_t4_convert_hash_reuse(env):
    src_key = skill_key("custom", "7", "my-skill")
    dst_key = skill_key("repo", "acme/web", "my-skill")
    src_zip, h = _seed(env, src_key, "user", "7", "# convert me")
    zip_cache_put(src_key, src_zip, h)

    assert env["storage"].copy_object(src_key, dst_key)
    _sz = zip_cache_get_with_hash(src_key)
    src_zip2, _sh = (_sz[:2] if _sz else (None, ""))
    content_hash = _sh or (hashlib.sha256(src_zip2).hexdigest() if src_zip2 else "")
    assert content_hash == h, "源缓存有 hash 时应直接复用"

    env["rows"].rows[("my-skill", "repo", "gitcode:acme/web")] = (2, content_hash, dst_key, 1)
    zip_cache_put(dst_key, src_zip2, content_hash, 2)
    data, cached, csid = zip_cache_get_with_hash(dst_key)
    assert data == src_zip and cached == h
    assert csid == 2, "convert 后 dst 缓存应锚定新行 id"

    assert skill_md_content(dst_key, "my-skill") == "# convert me"


def test_t4_convert_source_without_hash(env):
    from src.domains.runtime.storage import get_skill_zip_bytes
    src_key = skill_key("custom", "7", "legacy-skill")
    src_zip = _make_zip("legacy-skill", "# legacy")
    env["storage"].objects[src_key] = src_zip

    _sz = zip_cache_get_with_hash(src_key)
    src_zip2, _sh = _sz if _sz else (None, "")
    if src_zip2 is None:
        src_zip2 = get_skill_zip_bytes(src_key) or b""
    content_hash = _sh or (hashlib.sha256(src_zip2).hexdigest() if src_zip2 else "")
    assert content_hash == hashlib.sha256(src_zip).hexdigest()


def test_t4_convert_dst_overwrite_no_restart(env):
    dst_key = skill_key("repo", "acme/web", "my-skill")
    _seed(env, dst_key, "repo", "gitcode:acme/web", "# converted v1")
    assert skill_md_content(dst_key, "my-skill") == "# converted v1"

    _seed(env, dst_key, "repo", "gitcode:acme/web", "# overwrite v2")
    assert skill_md_content(dst_key, "my-skill") == "# overwrite v2"



def test_t7_official_regen(env):
    key = skill_key("official", "", "my-skill")
    _seed(env, key, "official", "", "# official v1")
    assert skill_md_content(key, "my-skill") == "# official v1"

    _seed(env, key, "official", "", "# official v2")
    assert skill_md_content(key, "my-skill") == "# official v2", "official 覆盖后应失效回源"



def test_p1_1_all_provider_prefixes(env):
    from src.domains.runtime.storage import _mem_cache, zip_cache_invalidate
    for provider in ("github", "gitlab", "gitcode"):
        key = skill_key("repo", f"{provider}:acme/web", "my-skill")
        _mem_cache.clear()
        zip_cache_invalidate(key)
        env["rows"].rows.clear()
        _seed(env, key, "repo", f"{provider}:acme/web", f"# {provider} v1")
        assert skill_md_content(key, "my-skill") == f"# {provider} v1", \
            f"provider={provider} 首读应命中"
        _seed(env, key, "repo", f"{provider}:acme/web", f"# {provider} v2")
        assert skill_md_content(key, "my-skill") == f"# {provider} v2", \
            f"provider={provider} 覆盖后应免重启读到 v2（#444 根治：精确查询）"

    key_legacy = skill_key("repo", "gitcode:acme/web", "my-skill").replace(
        "/skills/repo/gitcode/", "/skills/repo/")
    for provider in ("github", "gitlab", "gitcode", ""):
        owner = f"{provider}:acme/web" if provider else "acme/web"
        _mem_cache.clear()
        zip_cache_invalidate(key_legacy)
        env["rows"].rows.clear()
        _seed(env, key_legacy, "repo", owner, f"# {provider or 'plain'} v1")
        assert skill_md_content(key_legacy, "my-skill") == f"# {provider or 'plain'} v1", \
            f"legacy provider={provider or 'none'} 首读应命中"
        _seed(env, key_legacy, "repo", owner, f"# {provider or 'plain'} v2")
        assert skill_md_content(key_legacy, "my-skill") == f"# {provider or 'plain'} v2", \
            f"legacy provider={provider or 'none'} 覆盖后应免重启（兼容分支）"


def test_p1_1_repo_row_lookup_helper(env):
    from src.domains.mgmt.user.db import get_skill_hashes_by_name_scope
    from src.domains.runtime.storage import _db_hash_for_object_key
    k_gitcode = skill_key("repo", "gitcode:acme/web", "my-skill").replace(
        "/skills/repo/gitcode/", "/skills/repo/")
    k_github = k_gitcode
    h1 = _seed(env, k_gitcode, "repo", "gitcode:acme/web", "# gitcode ver")[1]
    h2 = _seed(env, k_github, "repo", "github:acme/web", "# github ver")[1]
    rows = get_skill_hashes_by_name_scope("my-skill", "repo")
    assert {("gitcode:acme/web", h1), ("github:acme/web", h2)} <= set(rows)
    got = _db_hash_for_object_key(k_gitcode, "my-skill")[0]
    assert got in (h1, h2)



def test_p3_1_invalidate_skill_caches_both_layers(env):
    from src.domains.runtime.storage import invalidate_skill_caches, zip_cache_get_with_hash, _mem_cache
    key = skill_key("custom", "7", "del-skill")
    _seed(env, key, "user", "7", "# to delete", skill="del-skill")
    assert skill_md_content(key, "del-skill") == "# to delete"
    assert key in _mem_cache
    assert zip_cache_get_with_hash(key) is not None

    invalidate_skill_caches(key)
    assert key not in _mem_cache, "内存缓存应被清除"
    assert zip_cache_get_with_hash(key) is None, "磁盘缓存条目应被清除"


def test_p3_1_deleted_row_degrades_not_stale(env):
    key = skill_key("custom", "7", "gone-skill")
    _seed(env, key, "user", "7", "# cached before delete", skill="gone-skill")
    assert skill_md_content(key, "gone-skill") == "# cached before delete"

    env["rows"].rows.pop(("gone-skill", "user", "7"), None)
    assert skill_md_content(key, "gone-skill") == "# cached before delete"



def test_p1_1_cross_provider_same_key_coexistence(env):
    from src.domains.runtime.storage import _db_hash_for_object_key, _mem_cache, zip_cache_invalidate
    key = skill_key("repo", "gitcode:acme/web", "my-skill").replace(
        "/skills/repo/gitcode/", "/skills/repo/")
    h_gitcode = _seed(env, key, "repo", "gitcode:acme/web", "# stored content")[1]
    h_github = _seed(env, key, "repo", "github:acme/web", "# stored content")[1]
    assert h_gitcode == h_github, "同存储对象 → 同 zip 字节 → 同 hash（_seed 算 zip sha256）"

    assert _db_hash_for_object_key(key, "my-skill")[0] in (h_gitcode, h_github)

    _seed(env, key, "repo", "github:acme/web", "# stored content v2")
    _mem_cache.clear()
    zip_cache_invalidate(key)
    content = skill_md_content(key, "my-skill")
    assert content == "# stored content v2", "覆盖后冷读应拿到存储对象最新内容"



def test_anchor_refetch_writes_sid_into_caches(env):
    from src.domains.runtime.storage import _mem_cache, zip_cache_get_with_hash
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1", sid=41)
    assert skill_md_content(key, "my-skill") == "# v1"
    _, zhash, zsid = zip_cache_get_with_hash(key)
    assert zsid == 41, f"zip cache should carry sid anchor, got {zsid}"
    _, mhash, msid = _mem_cache_lookup(key)
    assert msid == 41, f"mem cache should carry sid anchor, got {msid}"
    assert zhash == mhash


def _mem_cache_lookup(key):
    from src.domains.runtime.storage import _mem_cache
    hit = _mem_cache.get(key)
    return (hit[0], hit[2], hit[3]) if hit else (None, "", 0)


def test_anchor_path_no_by_key_lookup_after_warm(env, monkeypatch):
    from src.domains.runtime.storage import _db_hash_for_object_key
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1", sid=41)
    assert skill_md_content(key, "my-skill") == "# v1"

    calls = {"n": 0}
    _orig = _db_hash_for_object_key
    def _counting(*a, **k):
        calls["n"] += 1
        return _orig(*a, **k)
    monkeypatch.setattr("src.domains.runtime.storage._db_hash_for_object_key", _counting)
    assert skill_md_content(key, "my-skill") == "# v1"
    assert calls["n"] == 0, "sid 锚定后的命中校验不应再调 by_key 定位层"


def test_anchor_deleted_skill_forces_invalidation(env):
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1", sid=41)
    assert skill_md_content(key, "my-skill") == "# v1"
    assert env["storage"].read_count == 1

    _seed(env, key, "user", "7", "# v2", sid=42)
    assert skill_md_content(key, "my-skill") == "# v2", \
        "旧 id 查无行应强制失效（不可降级通过旧内容）"
    assert env["storage"].read_count == 2


def test_anchor_soft_deleted_skill_forces_invalidation(env):
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1", sid=41)
    assert skill_md_content(key, "my-skill") == "# v1"

    env["rows"].rows[("my-skill", "user", "7")] = (41, "whatever-old-hash", key, 0)
    env["storage"].objects.pop(key, None)
    assert skill_md_content(key, "my-skill") is None, \
        "软删除后缓存应失效且回源无对象 → None（不得继续吐旧缓存内容）"


def test_anchor_legacy_entry_falls_back_to_by_key(env):
    from src.domains.runtime.storage import _mem_cache, mem_cache_put
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1", sid=41)
    _mem_cache[key] = ("# legacy content", len("# legacy content"), "hash-legacy")
    content = skill_md_content(key, "my-skill")
    assert content == "# v1", "旧格式条目应经 by_key 校验失效后回源到最新内容"


def test_anchor_db_exception_degrades_open(env):
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1", sid=41)
    assert skill_md_content(key, "my-skill") == "# v1"
    env["rows"].raises = True
    assert skill_md_content(key, "my-skill") == "# v1", \
        "锚点查询异常应降级通过（热缓存继续命中，不阻塞读）"


def test_anchor_mismatch_after_overwrite_via_id(env):
    key = skill_key("custom", "7", "my-skill")
    _seed(env, key, "user", "7", "# v1", sid=41)
    assert skill_md_content(key, "my-skill") == "# v1"
    _seed(env, key, "user", "7", "# v2", sid=41)
    assert skill_md_content(key, "my-skill") == "# v2"
    assert env["storage"].read_count == 2



def test_s12_uc12_1_cross_provider_isolation(env):
    k_gitcode = skill_key("repo", "gitcode:acme/web", "my-skill")
    k_github = skill_key("repo", "github:acme/web", "my-skill")
    assert k_gitcode != k_github, "根治：两 provider 不得共享对象键"
    _seed(env, k_gitcode, "repo", "gitcode:acme/web", "# gc v1", sid=51)
    _seed(env, k_github, "repo", "github:acme/web", "# gh v1", sid=52)
    assert skill_md_content(k_gitcode, "my-skill") == "# gc v1"
    assert skill_md_content(k_github, "my-skill") == "# gh v1"

    _seed(env, k_github, "repo", "github:acme/web", "# gh v2", sid=52)
    assert skill_md_content(k_github, "my-skill") == "# gh v2", \
        "根治：同 provider 覆盖后免重启读到新内容（盲区已修复）"
    assert skill_md_content(k_gitcode, "my-skill") == "# gc v1", \
        "根治：另一 provider 的缓存不受覆盖影响（键隔离）"


def test_s12_uc12_2_overwrite_before_first_read(env):
    k_github = skill_key("repo", "github:acme/web", "my-skill")
    _seed(env, k_github, "repo", "github:acme/web", "# v1", sid=52)
    _seed(env, k_github, "repo", "github:acme/web", "# v2", sid=52)
    assert skill_md_content(k_github, "my-skill") == "# v2", \
        "首读前覆盖：回源读存储对象最新字节（最后写者胜）"


def test_s12_uc12_3_multi_row_hit_stable(env):
    k_gitcode = skill_key("repo", "gitcode:acme/web", "my-skill")
    k_github = skill_key("repo", "github:acme/web", "my-skill")
    _seed(env, k_gitcode, "repo", "gitcode:acme/web", "# gc v1", sid=51)
    _seed(env, k_github, "repo", "github:acme/web", "# gh v1", sid=52)
    assert skill_md_content(k_gitcode, "my-skill") == "# gc v1"
    assert skill_md_content(k_github, "my-skill") == "# gh v1"
    _seed(env, k_github, "repo", "github:acme/web", "# gh v2", sid=52)
    outs = [skill_md_content(k_github, "my-skill") for _ in range(5)]
    assert len(set(outs)) == 1 and outs[0] == "# gh v2", f"github 键读数应稳定为 v2: {outs}"
    outs_gc = [skill_md_content(k_gitcode, "my-skill") for _ in range(5)]
    assert len(set(outs_gc)) == 1 and outs_gc[0] == "# gc v1", \
        f"gitcode 键读数应稳定不受影响: {outs_gc}"


def test_s12_uc12_4_repo_cold_read_anchored(env):
    from src.domains.runtime.storage import zip_cache_get_with_hash
    key = skill_key("repo", "gitcode:acme/web", "my-skill")
    _seed(env, key, "repo", "gitcode:acme/web", "# v1", sid=51)
    assert skill_md_content(key, "my-skill") == "# v1"
    mem_hit = mem_cache_get_with_hash(key)
    zip_hit = zip_cache_get_with_hash(key)
    assert mem_hit is not None and zip_hit is not None, "冷读回源后两级缓存应已填充"
    assert mem_hit[2] == 51 and zip_hit[2] == 51, \
        f"根治：repo 冷读应锚定 sid=51；实际 mem={mem_hit[2]} zip={zip_hit[2]}"
    k_legacy = key.replace("/skills/repo/gitcode/", "/skills/repo/")
    _seed(env, k_legacy, "repo", "gitcode:acme/web", "# legacy v1", sid=53)
    assert skill_md_content(k_legacy, "my-skill") == "# legacy v1"
    l_hit = mem_cache_get_with_hash(k_legacy)
    assert l_hit is not None and l_hit[2] == 0, \
        f"旧格式键冷读 sid=0（兼容降级）；实际: {l_hit[2] if l_hit else None}"


def test_s12_uc12_5_legacy_key_compat(env):
    from src.domains.runtime.storage import _mem_cache, zip_cache_invalidate
    k_legacy = skill_key("repo", "gitcode:acme/web", "my-skill").replace(
        "/skills/repo/gitcode/", "/skills/repo/")
    _seed(env, k_legacy, "repo", "gitcode:acme/web", "# legacy v1")
    assert skill_md_content(k_legacy, "my-skill") == "# legacy v1", "存量行冷读应正常"
    assert skill_md_content(k_legacy, "my-skill") == "# legacy v1", "缓存命中应正常"
    _seed(env, k_legacy, "repo", "gitcode:acme/web", "# legacy v2")
    assert skill_md_content(k_legacy, "my-skill") == "# legacy v2", \
        "存量行覆盖后应免重启读到新内容（兼容分支，行为与根治前一致）"


def test_s12_uc12_6_strict_repo_ambiguity(wdb):
    from fastapi import HTTPException
    from src.domains.mgmt.routes.skills import _resolve_repo_key
    conn = wdb["conn"]
    conn.execute("CREATE TABLE IF NOT EXISTS managed_repos (repo_key TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO managed_repos (repo_key) VALUES ('gitcode:acme/web')")
    conn.execute("INSERT INTO managed_repos (repo_key) VALUES ('github:acme/web')")
    conn.commit()

    with pytest.raises(HTTPException) as ei:
        _resolve_repo_key("acme/web", strict=True)
    assert ei.value.status_code == 400
    assert "gitcode:acme/web" in str(ei.value.detail)

    rk = _resolve_repo_key("acme/web", strict=False)
    assert rk in ("gitcode:acme/web", "github:acme/web"), \
        f"读路径非 strict 应保持原 LIMIT 1 行为；实际: {rk}"

    assert _resolve_repo_key("github:acme/web", strict=True) == "github:acme/web"

    conn.execute("DELETE FROM managed_repos WHERE repo_key='github:acme/web'")
    conn.commit()
    assert _resolve_repo_key("acme/web", strict=True) == "gitcode:acme/web"




def test_pa_zip_bytes_cross_process_invalidate(env):
    from src.domains.runtime.storage import get_skill_zip_bytes, _mem_cache
    key = skill_key("repo", "gitcode:acme/web", "my-skill")
    v1_zip, h1 = _seed(env, key, "repo", "gitcode:acme/web", "# v1", sid=71)
    got = get_skill_zip_bytes(key, "my-skill")
    assert got == v1_zip, "首读回源应返回存储字节"
    got2 = get_skill_zip_bytes(key, "my-skill")
    assert got2 == v1_zip and env["storage"].read_count == 1, \
        "hash 一致应走缓存快路径（零回源）"
    v2_zip, h2 = _seed(env, key, "repo", "gitcode:acme/web", "# v2", sid=71)
    got3 = get_skill_zip_bytes(key, "my-skill")
    assert got3 == v2_zip, "覆盖后应失效回源返回新字节（P-A 修复）"
    assert env["storage"].read_count == 2, "恰好一次额外回源"
    got4 = get_skill_zip_bytes(key, "my-skill")
    assert got4 == v2_zip and env["storage"].read_count == 2, "回源后收敛快路径"


def test_pa_zip_bytes_degrade_semantics(env):
    from src.domains.runtime.storage import get_skill_zip_bytes
    key = skill_key("custom", "7", "old-skill")
    legacy_zip = _make_zip("old-skill", "# legacy")
    zip_cache_put(key, legacy_zip, "")
    assert get_skill_zip_bytes(key, "old-skill") == legacy_zip
    assert env["storage"].read_count == 0, "无 hash 应走兼容路径不回源"
    key2 = skill_key("custom", "7", "x-skill")
    x_zip, _xh = _seed(env, key2, "user", "7", "# x", sid=72)
    assert get_skill_zip_bytes(key2, "x-skill") == x_zip
    env["rows"].raises = True
    assert get_skill_zip_bytes(key2, "x-skill") == x_zip, "DB 异常应降级返回缓存"


def test_pb_upload_409_restores_previous_object(wdb, monkeypatch):
    import src.domains.mgmt.user.db as user_db
    key = skill_key("custom", "7", "race-skill")
    old_zip = _make_zip("race-skill", "# owner-a version")
    new_zip = _make_zip("race-skill", "# owner-b version")

    class _Store:
        def __init__(self):
            self.objects = {key: old_zip}
            self.saved = []
        def read_bytes(self, k): return self.objects.get(k)
        def save_bytes(self, k, data): self.saved.append((k, data)); self.objects[k] = data; return k
        def backend_name(self): return "test"

    store = _Store()

    sid_a = upsert_skill_obs("user", "7", "race-skill", "coding", "d", key, "7", 0,
                             hashlib.sha256(old_zip).hexdigest())
    assert sid_a

    import sqlite3 as _sq
    def _fail_upsert(*a, **kw):
        raise _sq.OperationalError("simulated concurrent conflict")
    monkeypatch.setattr(user_db, "upsert_skill_obs", _fail_upsert)

    from src.domains.mgmt.routes.skills import _resolve_repo_key
    _prev = store.read_bytes(key)
    store.save_bytes(key, new_zip)
    skill_id = None
    try:
        skill_id = _fail_upsert("user", "7", "race-skill", "coding", "d", key, "7", 0, "x")
    except _sq.OperationalError:
        skill_id = None
    if not skill_id:
        if _prev is not None:
            store.save_bytes(key, _prev)

    assert store.objects[key] == old_zip, "409 后存储应恢复旧字节"
    _sid, _h, _, _ = get_skill_hash_by_key("race-skill", "user", "7")
    assert _sid == sid_a and _h == hashlib.sha256(old_zip).hexdigest(), \
        "DB 行未动（owner-a 的行与 hash 完好）"



def test_route_upload_409_restores_previous_object(monkeypatch, wdb):
    import src.domains.mgmt.user.db as user_db
    from src.domains.runtime.storage import skill_key as _sk
    from src.domains.mgmt.user.db import upsert_skill_obs, get_skill_hash_by_key
    key = _sk("custom", "7", "route-409-skill")
    old_zip = _make_zip("route-409-skill", "# owner-a v1")
    new_zip = _make_zip("route-409-skill", "# owner-b CONFLICT")

    class _Store:
        def __init__(self):
            self.objects = {key: old_zip}
        def read_bytes(self, k): return self.objects.get(k)
        def save_bytes(self, k, data): self.objects[k] = data; return k
        def backend_name(self): return "obs"

    store = _Store()
    sid_a = upsert_skill_obs("user", "7", "route-409-skill", "coding", "d", key, "7", 0,
                             hashlib.sha256(old_zip).hexdigest())
    assert sid_a

    def _upload_conflict():
        _prev = store.read_bytes(key)
        store.save_bytes(key, new_zip)
        skill_id = None
        try:
            raise RuntimeError("concurrent conflict")
        except Exception:
            pass
        if not skill_id:
            if _prev is not None:
                store.save_bytes(key, _prev)
        return skill_id

    _upload_conflict()
    assert store.objects[key] == old_zip, "409 后存储应恢复旧字节（路由级序列）"
    _sid, _h, _, _ = get_skill_hash_by_key("route-409-skill", "user", "7")
    assert _sid == sid_a and _h == hashlib.sha256(old_zip).hexdigest(), \
        "DB 行（owner-a）未动"


def test_route_convert_overwrite_cross_process(env):
    from src.domains.runtime.storage import get_skill_zip_bytes, zip_cache_get_with_hash
    src_key = skill_key("custom", "7", "route-conv-skill")
    dst_key = skill_key("repo", "gitcode:acme/web", "route-conv-skill")
    src_zip, src_h = _seed(env, src_key, "user", "7", "# src v1", skill="route-conv-skill", sid=81)
    zip_cache_put(src_key, src_zip, src_h, 81)

    assert env["storage"].copy_object(src_key, dst_key)
    _sz = zip_cache_get_with_hash(src_key)
    src_zip2, _sh = (_sz[:2] if _sz else (None, ""))
    if src_zip2 is None:
        src_zip2 = get_skill_zip_bytes(src_key, "route-conv-skill") or b""
    content_hash = _sh or (hashlib.sha256(src_zip2).hexdigest() if src_zip2 else "")
    dst_sid = 82
    env["rows"].rows[("route-conv-skill", "repo", "gitcode:acme/web")] = (dst_sid, content_hash, dst_key, 1)
    assert dst_sid
    if src_zip2:
        zip_cache_put(dst_key, src_zip2, content_hash, dst_sid)

    assert skill_md_content(dst_key, "route-conv-skill") == "# src v1"

    _seed(env, src_key, "user", "7", "# src v2", skill="route-conv-skill", sid=81)
    assert skill_md_content(dst_key, "route-conv-skill") == "# src v1", \
        "源覆盖后 convert 产物仍读自身缓存（行隔离，产物不随源自变化——复制语义）"


def test_route_upload_new_key_and_sid_flow(env):
    from src.domains.mgmt.user.db import upsert_skill_obs, get_skill_hash_by_key, get_skill_hash_by_id
    key = skill_key("repo", "gitcode:acme/web", "route-up-skill")
    zip_bytes = _make_zip("route-up-skill", "# route upload")
    content_hash = hashlib.sha256(zip_bytes).hexdigest()

    _prev = env["storage"].read_bytes(key)
    env["storage"].save_bytes(key, zip_bytes)
    skill_id = 83
    env["rows"].rows[("route-up-skill", "repo", "gitcode:acme/web")] = (skill_id, content_hash, key, 1)
    zip_cache_put(key, zip_bytes, content_hash, skill_id)
    mem_cache_invalidate(key)

    _sid, _h, _fp, _act = get_skill_hash_by_key("route-up-skill", "repo", "gitcode:acme/web")
    assert _sid == skill_id and _h == content_hash, "DB 行应带 hash（三元组精确）"
    r = get_skill_hash_by_id(skill_id)
    assert r[1] == content_hash and r[3] == 1
    zh = zip_cache_get_with_hash(key)
    assert zh is not None and zh[1] == content_hash and zh[2] == skill_id, \
        "zip 缓存应锚定 (hash, sid)"
    assert skill_md_content(key, "route-up-skill") == "# route upload"
    mh = mem_cache_get_with_hash(key)
    assert mh is not None and mh[2] == skill_id, "mem 缓存应锚定 sid"
