"""Issue #6185: 团队组织「选择引擎」公共引擎被字符串 org_id="0" 过滤剔除。

哨兵族归一由 ``src.kernel.org_scope`` 单点提供，已由
``tests/api/test_org_id_sentinel_normalization.py`` 在单元层锁定。本用例走
``dashboard.get_dashboard`` 与场景复制 ``_scene_copy_allowed_engines`` 的真实
路径，证明公共引擎（None / "" / 0 / "0"）在团队组织视角下不会被静默剔除，
其它组织私有引擎仍被隔离。

覆盖：
1. 团队组织视角保留「公共引擎 + 本组织私有引擎」，其它组织私有引擎仍隔离；
2. vod / issue / coding / qa / sre 五角色口径一致；
3. 个人组织视角公共引擎照常出现（不隔离公共池）；
4. 场景复制 ``_scene_copy_allowed_engines`` 不静默清洗 "0" 公共引擎。
"""
import os
import datetime

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

import pytest

from src.api.main import app  # noqa: F401 - 触发路由注册
from src.kernel.session_manager import db, db_lock
from src.domains.insight.routes import dashboard as dash
from src.domains.runtime import public as rt_public
from src.domains.mgmt.user import org_db
from src.domains.mgmt.auth import grape_account_db

_DB = os.environ["DEVOPS_DB_PATH"]
_USER = {}
_TEAM_ORG = {}
_PERSONAL_ORG = {}
_ALL_TYPES = ["vod", "issue", "coding", "qa", "sre"]


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _mk_engine(runtime_id, org_id):
    return {
        "runtime_id": runtime_id,
        "name": "opencode-6185",
        "status": "online",
        "healthy": True,
        "installed": True,
        "credential_id": 0,
        "last_seen_at": _now_iso(),
        "device_name": "",
        "owner_name": "",
        "owner_id": "",
        "scope": "global",
        "tags": ["all"],
        "alias": "",
        "scene_tags": ["default"],
        "org_id": org_id,
        "host_name": "",
        "engine_uid": "",
        "role_tags_raw": "",
    }


_SHARED_IDS = [618500, 618501, 618502, 618503]  # None / "" / 0 / "0"
_OWN_ID = 618510
_OTHER_ID = 618520


def _fake_engine_list():
    return [
        _mk_engine(_SHARED_IDS[0], None),
        _mk_engine(_SHARED_IDS[1], ""),
        _mk_engine(_SHARED_IDS[2], 0),
        _mk_engine(_SHARED_IDS[3], "0"),
        _mk_engine(_OWN_ID, _TEAM_ORG["id"]),
        _mk_engine(_OTHER_ID, "other-org-191"),
    ]


def setup_module():
    _USER.update(grape_account_db.create_grape_account(
        "test6185", email=None, password="test123") or {})
    if not _USER:
        _USER.update(grape_account_db.get_grape_account_by_username("test6185") or {})
    _TEAM_ORG.update(org_db.create_org("team6185", "team6185", str(_USER["id"])) or {})
    _PERSONAL_ORG.update(
        org_db.create_org("personal6185", "personal6185", str(_USER["id"]),
                          is_personal=1) or {})
    with db_lock:
        c = db.cursor()
        for at, dn, ord_num in [("vod", "VOD Agent", 1), ("issue", "Issue Agent", 2),
                                ("coding", "Coding Agent", 3), ("qa", "QA Agent", 4),
                                ("sre", "SRE Agent", 5)]:
            c.execute(
                "INSERT OR REPLACE INTO agent_type (agent_type, display_name, description, "
                "icon, order_num, subscribe_events) VALUES (?,?,?,?,?,?)",
                (at, dn, f"Description for {at}", "●", ord_num, "[]"))
        db.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) "
            "VALUES (?,?,?,?)", ("gitcode:org/test6185", "org", "test6185", "org/test6185"))
        db.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) "
            "VALUES (?,?,1,1)", (_USER["id"], "gitcode:org/test6185"))
        db.commit()


def teardown_module():
    for org in (_TEAM_ORG, _PERSONAL_ORG):
        if org.get("id"):
            org_db.delete_org(str(org["id"]))
    if _USER.get("id"):
        grape_account_db.soft_delete_account(_USER["id"])


@pytest.fixture(autouse=True)
def _stub_query_engines(monkeypatch):
    monkeypatch.setattr(rt_public, "query_engines",
                        lambda *a, **k: _fake_engine_list())


def _dashboard(user_org_id):
    user = {"id": str(_USER["id"]), "username": "test6185",
            "org_id": user_org_id, "org_role": "owner"}
    return dash.get_dashboard("org", "test6185", user=user)


class TestTeamOrgKeepsSharedAndOwnEngines:
    def test_shared_and_own_kept_other_isolated(self):
        out = _dashboard(str(_TEAM_ORG["id"]))
        for atype in _ALL_TYPES:
            ids = [e["id"] for e in out["agent_engines"][atype]]
            assert _SHARED_IDS[0] in ids, f"{atype}: org_id=None 公共引擎被剔除"
            assert _SHARED_IDS[1] in ids, f"{atype}: org_id='' 公共引擎被剔除"
            assert _SHARED_IDS[2] in ids, f"{atype}: org_id=0 公共引擎被剔除"
            assert _SHARED_IDS[3] in ids, f"{atype}: org_id='0' 公共引擎被剔除"
            assert _OWN_ID in ids, f"{atype}: 本组织私有引擎被剔除"
            assert _OTHER_ID not in ids, f"{atype}: 其它组织私有引擎未隔离"

    def test_five_roles_have_same_shared_visibility(self):
        out = _dashboard(str(_TEAM_ORG["id"]))
        shared_views = []
        for atype in _ALL_TYPES:
            ids = {e["id"] for e in out["agent_engines"][atype]}
            shared_views.append(tuple(sorted(i for i in ids if i in _SHARED_IDS)))
        assert len(set(shared_views)) == 1, f"五角色公共引擎可见性分叉: {shared_views}"


def test_personal_org_keeps_shared_engines():
    out = _dashboard(str(_PERSONAL_ORG["id"]))
    for atype in _ALL_TYPES:
        ids = [e["id"] for e in out["agent_engines"][atype]]
        for rid in _SHARED_IDS:
            assert rid in ids, f"{atype}: 个人组织视角公共引擎被剔除"


def test_scene_copy_allowed_engines_keeps_shared_string_zero():
    from src.domains.mgmt.routes import scenes as sc
    allowed = sc._scene_copy_allowed_engines(
        "gitcode:org/test6185", "test6185", str(_TEAM_ORG["id"]))
    ids = allowed("coding")
    for rid in _SHARED_IDS:
        assert rid in ids, f"场景复制静默清洗公共引擎 id={rid}"
    assert _OWN_ID in ids, "场景复制误删本组织私有引擎"
    assert _OTHER_ID not in ids, "场景复制未隔离其它组织私有引擎"
