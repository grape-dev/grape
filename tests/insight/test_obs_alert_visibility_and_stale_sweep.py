"""可观测性告警三处口径回归(dev 现场"所有项目都显示当前无告警"的复盘)。

钉死三件容易再犯的事:
1. **repo 视图不再丢设备维度事件**：`?repo=` 请求下,设备级(runtime:<id>)告警必须一起返回,
   否则"项目里有设备告警"永远看不见(原来 `dim_keys = [] if repo` 整段丢弃)。
2. **summary 与 events 同口径**：横幅条数必须等于同一份过滤结果里的 firing 数,
   不能一个按全局算、一个按可见范围算(横幅说有、面板一条没有)。
3. **本人名下已托管仓库要可见**：`user_repos` 是同步缓存,漏同步时用 `managed_repos` 的
   owner 归属兜底,否则这些仓库上的告警直接 404 / 被过滤掉。
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alerts as al  # noqa: E402

UID = 9911
REPO = "gitcode:org/alert-scope-mine"
DEV_DIM = "runtime:987654"


def _insight_uses_external_dsn() -> bool:
    """insight 域是否指向外部库（真 MySQL DSN 优先于 sqlite 测试后端）。

    这类用例要建/删 `obs_alert_events` 行：一旦 insight 域解析到 dev/生产库，
    清理动作就会**清空真实告警历史**（踩过一次）。所以在外部库上一律跳过。
    """
    try:
        from src.kernel import db_registry
        return bool(db_registry.uses_own_dsn("insight"))
    except Exception:
        return True


pytestmark = pytest.mark.skipif(
    _insight_uses_external_dsn(),
    reason="insight 域指向外部库：本用例会写/删 obs_alert_events，绝不在非测试库上跑")

# 只清理本用例自己插入的行（按 id 记账），永不 DELETE 全表。
_INSERTED: list = []


def _pair():
    """告警事件在 insight 域的库里（模块内一律 db_pair("insight")），测试必须落同一个库。"""
    from src.kernel.owner_db import db_pair
    return db_pair("insight")


def _clean():
    db, db_lock = _pair()
    with db_lock:
        c = db.cursor()
        for _id in list(_INSERTED):
            try:
                c.execute("DELETE FROM obs_alert_events WHERE id=?", (_id,))
            except Exception:
                pass
        _INSERTED.clear()
        try:
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
        except Exception:
            pass
        db.commit()


def _grant(repo_key):
    db, db_lock = _pair()
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (UID, repo_key, owner, name))
        db.commit()


def _event(rule_id, dim_key, repo_key, status, last_seen, severity="warning", level="user"):
    db, db_lock = _pair()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status, source, metric,"
            " value, threshold, dim_key, repo_key, first_fired_at, last_seen_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rule_id, f"rule_{rule_id}", level, severity, status, "metric", "cpu", 90.0, 80.0,
             dim_key, repo_key, last_seen, last_seen, last_seen, last_seen),
        )
        try:
            _INSERTED.append(int(getattr(c, "lastrowid", 0) or 0))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _clean()
    yield
    _clean()


def _user():
    return {"id": UID, "username": "alert-scope-user", "org_id": "", "role": "member"}


def test_repo_view_keeps_device_events(monkeypatch):
    """repo 视图下设备维度事件不得丢(原 `dim_keys = [] if repo` 的回归)。"""
    now = datetime.now(timezone.utc).isoformat()
    _event(1, f"repo:{REPO}", REPO, "firing", now)
    _event(2, DEV_DIM, "", "firing", now)

    from src.domains.insight.observability import overview as ov
    monkeypatch.setattr(ov, "visible_repo_keys", lambda user: [REPO])
    monkeypatch.setattr(al, "visible_runtime_dim_keys", lambda user, repos: [DEV_DIM])
    rows = al.list_events(_user(), status="firing", limit=50, repo=REPO)
    dims = {r["dim_key"] for r in rows}
    assert f"repo:{REPO}" in dims
    assert DEV_DIM in dims, "repo 视图把设备维度事件丢掉了"
    by_dim = {r["dim_key"]: r for r in rows}
    assert by_dim[DEV_DIM]["scope_kind"] == "device"
    assert by_dim[f"repo:{REPO}"]["scope_kind"] == "repo"


def test_summary_matches_repo_scoped_events(monkeypatch):
    """横幅条数与事件列表同口径：不可见仓库的 firing 不能算进 summary。"""
    from src.domains.insight.routes.observability import obs_alerts

    now = datetime.now(timezone.utc).isoformat()
    _event(3, f"repo:{REPO}", REPO, "firing", now)
    _event(4, "repo:gitcode:org/alert-invisible", "gitcode:org/alert-invisible", "firing", now)

    from src.domains.insight.observability import overview as ov
    monkeypatch.setattr(ov, "visible_repo_keys", lambda user: [REPO])
    monkeypatch.setattr(al, "visible_runtime_dim_keys", lambda user, repos: [])
    out = obs_alerts(status="", limit=50, repo=REPO, user=_user())
    assert out["summary"]["firing"] == len([e for e in out["events"] if e["status"] == "firing"])
    assert out["summary"]["firing"] == 1, out["summary"]
    assert all(e["repo_key"] == REPO for e in out["events"])


def test_owned_managed_repo_fallback(monkeypatch):
    """user_repos 缺行时,按 managed_repos 的 owner 归属兜底可见。"""
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public

    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(mgmt_public, "list_owned_managed_repos",
                        lambda names: [REPO] if "alert-scope-user" in (names or []) else [])
    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: True)

    assert REPO in ov.visible_repo_keys(_user())
    # 会话落在 org_id='0'（没有真实组织行,is_org_personal 会返回 False）也必须按个人口径兜底
    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    u = dict(_user(), org_id="0")
    assert REPO in ov.visible_repo_keys(u), "org_id='0' 会话走了团队隔离,兜底失效"


def test_stale_sweep_resolves_orphan_and_stale(monkeypatch):
    """孤儿设备(维度已不存在)与长时间没再评估的 firing 都要收口;新鲜的不能动。"""
    now = datetime.now(timezone.utc)
    fresh = now.isoformat()
    old = (now - timedelta(hours=10)).isoformat()
    _event(5, "runtime:424242", "", "firing", fresh)      # 凭据已删除 → orphan
    _event(6, f"repo:{REPO}", REPO, "firing", old)        # 10h 没再评估 → stale
    _event(7, "repo:gitcode:org/alert-alive", "gitcode:org/alert-alive", "firing", fresh)

    from src.domains.runtime import public as rt_public
    # list_credential_rows 列序：(id, name, device_name, scope, owner_id, owner_name, status, ...)
    monkeypatch.setattr(rt_public, "list_credential_rows",
                        lambda: [(424343, "alive-dev", "", "user", "1", "u", "active", fresh)])

    out = al.resolve_stale_events(now=now, max_stale_sec=6 * 3600)
    assert out["orphan"] == 1, out
    assert out["stale"] == 1, out

    db, db_lock = _pair()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT dim_key, status FROM obs_alert_events ORDER BY id")
        rows = dict(c.fetchall())
    assert rows["runtime:424242"] == "resolved"
    assert rows[f"repo:{REPO}"] == "resolved"
    assert rows["repo:gitcode:org/alert-alive"] == "firing"