"""Issue #4952: agent-runtimes / runtime-devices 响应 facets 契约测试。

口径：
- facets 在 q/scope/range 之后、type/scene/tag 过滤与分页切片之前派生，
  覆盖全量可见集并对 page_type / scene_tags / agent_tags 去重；
- facets 与 health_stats 同响应 piggyback，翻页稳定、选中筛选项后不消失；
- runtime-devices 同样下发 facets（设备侧场景/标签取自承载引擎）。
"""
import datetime as _dt
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_TZ = _dt.timezone.utc
_ENG_PREFIX = "rt4952facet-"
_DEV_PREFIX = "rt4952facetdev"


def _ts(seconds_ago: float) -> str:
    return (_dt.datetime.now(_TZ) - _dt.timedelta(seconds=seconds_ago)).isoformat()


def _headers():
    from tests.api.test_api_routes import _jwt_access_token, setup_module  # noqa: F401
    from src.kernel.session_manager import db as _db, db_lock as _dl
    with _dl:
        c = _db.cursor()
        c.execute("SELECT id, username FROM grape_accounts WHERE username='test_api'")
        row = c.fetchone()
    if not row:
        setup_module()
        with _dl:
            c = _db.cursor()
            c.execute("SELECT id, username FROM grape_accounts WHERE username='test_api'")
            row = c.fetchone()
    return {"Authorization": f"Bearer {_jwt_access_token(row[0], row[1])}"}


class TestAgentRuntimesFacets:
    def _setup_engines(self):
        rows = [
            ("rt4952facet-hermes-a", "online", 10, '["dev","prod"]', '["coding"]'),
            ("rt4952facet-hermes-c", "online", 10, '["prod"]', '["qa"]'),
            ("rt4952facet-codex-b", "online", 10, '["dev"]', '["all"]'),
            ("rt4952facet-codex-e", "online", 180, '["prod"]', '["sre"]'),
            ("rt4952facet-opencode-d", "offline", 3600, '["dev"]', '["issue"]'),
        ]
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_ENG_PREFIX + "%",))
            c.execute("DELETE FROM runtime_credentials WHERE name=?", ("cred-rt4952facet",))
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status) "
                "VALUES (?,?,?,?,?,?, 'active')",
                ("hcred-rt4952facet", "cred-rt4952facet", "dev-rt4952facet", "global", "", "tester"))
            cid = c.lastrowid
            for name, status, ago, scene, tags in rows:
                c.execute(
                    "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, "
                    "last_seen_at, scope, owner_id, scene_tags, agent_tags) VALUES (?,?,?,?,1,1,?,?,?,?,?)",
                    (name, name, cid, status, _ts(ago), "global", "", scene, tags))
            db.commit()
        return cid

    def _teardown(self, cid):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_ENG_PREFIX + "%",))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()

    def test_facets_full_visible_set(self):
        cid = self._setup_engines()
        try:
            d = client.get(f"/api/settings/agent-runtimes?page=1&page_size=2&q={_ENG_PREFIX}",
                           headers=_headers()).json()
            assert d["total"] == 5
            assert len(d["runtimes"]) == 2
            facets = d["facets"]
            assert facets["types"] == ["codex", "hermes", "opencode"]
            assert facets["scenes"] == ["dev", "prod"]
            assert set(facets["tags"]) == {"all", "coding", "issue", "qa", "sre"}
            assert d["health_stats"]["total"] == d["total"]
        finally:
            self._teardown(cid)

    def test_facets_stable_across_pages(self):
        cid = self._setup_engines()
        try:
            h = _headers()
            f1 = client.get(f"/api/settings/agent-runtimes?page=1&page_size=2&q={_ENG_PREFIX}",
                            headers=h).json()["facets"]
            f2 = client.get(f"/api/settings/agent-runtimes?page=3&page_size=2&q={_ENG_PREFIX}",
                            headers=h).json()["facets"]
            assert f1 == f2
        finally:
            self._teardown(cid)

    def test_facets_not_narrowed_by_type_filter(self):
        cid = self._setup_engines()
        try:
            d = client.get(
                f"/api/settings/agent-runtimes?page=1&page_size=1&q={_ENG_PREFIX}&type=codex",
                headers=_headers()).json()
            assert d["total"] == 2
            # 选中 type 后档位仍来自全量可见集（facets 先于 type 过滤）
            assert d["facets"]["types"] == ["codex", "hermes", "opencode"]
            assert d["facets"]["scenes"] == ["dev", "prod"]
        finally:
            self._teardown(cid)

    def test_facets_scoped_by_q(self):
        cid = self._setup_engines()
        try:
            d = client.get(
                f"/api/settings/agent-runtimes?page=1&page_size=1&q={_ENG_PREFIX}hermes",
                headers=_headers()).json()
            assert d["total"] == 2
            assert d["facets"]["types"] == ["hermes"]
            assert d["facets"]["scenes"] == ["dev", "prod"]
            assert set(d["facets"]["tags"]) == {"coding", "qa"}
        finally:
            self._teardown(cid)

    def test_clear_filters_returns_full_facets(self):
        cid = self._setup_engines()
        try:
            d = client.get("/api/settings/agent-runtimes?page=1&page_size=1",
                           headers=_headers()).json()
            assert "facets" in d
            assert set(d["facets"]["types"]) >= {"codex", "hermes", "opencode"}
        finally:
            self._teardown(cid)


class TestRuntimeDevicesFacets:
    def _setup(self):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_DEV_PREFIX + "-eng-%",))
            c.execute("DELETE FROM runtime_credentials WHERE name LIKE ?", (_DEV_PREFIX + "-cred-%",))
            cids = []
            for idx, eng in enumerate(("hermes", "codex", "opencode")):
                cname = f"{_DEV_PREFIX}-cred-{idx + 1}"
                c.execute(
                    "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_id, owner_name, status, last_seen_at) "
                    "VALUES (?,?,?,?,?,?, 'active', ?)",
                    ("h-" + cname, cname, f"{_DEV_PREFIX}-{idx + 1}", "global", "", "tester", _ts(10)))
                cid = c.lastrowid
                cids.append(cid)
                c.execute(
                    "INSERT INTO agent_runtimes (name, display_name, credential_id, status, healthy, installed, "
                    "last_seen_at, scope, owner_id, scene_tags, agent_tags) "
                    "VALUES (?,?,?,?,1,1,?,?,?,?,?)",
                    (f"{_DEV_PREFIX}-eng-{eng}", f"{_DEV_PREFIX}-eng-{eng}", cid, "online",
                     _ts(10), "global", "", '["dev"]', '["coding"]'))
                rid = c.lastrowid
                c.execute(
                    "INSERT INTO engine_capabilities (runtime_id, tag, enabled) VALUES (?,?,1)",
                    (rid, "coding"))
            db.commit()
        return cids

    def _teardown(self, cids):
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM engine_capabilities WHERE runtime_id IN "
                "(SELECT id FROM agent_runtimes WHERE name LIKE ?)", (_DEV_PREFIX + "-eng-%",))
            c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (_DEV_PREFIX + "-eng-%",))
            for cid in cids:
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()

    def test_devices_facets_present_and_stable(self):
        cids = self._setup()
        try:
            h = _headers()
            d1 = client.get(f"/api/settings/runtime-devices?page=1&page_size=1&q={_DEV_PREFIX}",
                            headers=h).json()
            d2 = client.get(f"/api/settings/runtime-devices?page=2&page_size=1&q={_DEV_PREFIX}",
                            headers=h).json()
            assert d1["total"] == 3
            assert "facets" in d1
            assert set(d1["facets"]["types"]) == {"hermes", "codex", "opencode"}
            assert d1["facets"]["scenes"] == ["dev"]
            assert d1["facets"]["tags"] == ["coding"]
            assert d1["facets"] == d2["facets"]
            assert d1["health_stats"]["total"] == d1["total"]
        finally:
            self._teardown(cids)

    def test_devices_facets_not_narrowed_by_type_filter(self):
        cids = self._setup()
        try:
            d = client.get(
                f"/api/settings/runtime-devices?page=1&page_size=1&q={_DEV_PREFIX}&type=codex",
                headers=_headers()).json()
            assert d["total"] == 1
            assert set(d["facets"]["types"]) == {"hermes", "codex", "opencode"}
        finally:
            self._teardown(cids)