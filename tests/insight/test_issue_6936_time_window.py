"""Issue #6936 — obs logs / plugin-calls 读侧 since/until 时区归一回归。

钉死的事（Spec 验收）：
1. 同刻 +08:00 写法与 Z 写法 total/items 完全一致（本地窗口不再 false-zero）；
2. -05:00 / 无偏移 / Z 三种写法归一结果与 astimezone(UTC) 等价；
3. 相对时间（1h/30m/7d）解析为 now−时长窗口（#5039：不再当字面串）；
4. 非法输入 → InvalidTimeRange（路由 400），禁止静默字面串比较；
5. total:0 响应携带生效 since/until（UTC）与 scoped_repos，空结果可自证过滤。

Seam：`lg.query` / `pa.query` 组合筛选行为 + `GET /api/obs/logs` / `GET /api/obs/plugin-calls`
（TestClient + require_org_member override）。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import logs as lg  # noqa: E402
from src.domains.insight.observability import plugin_audit as pa  # noqa: E402
from src.domains.insight.observability.time_window import (  # noqa: E402
    InvalidTimeRange,
    normalize_bound,
    resolve_window,
)

UID = 9963
REPO = "gitcode:org/tw-mine"
MARK = "tw6936"

# 固定刻（测试库为 sqlite 后端：无偏移输入按 UTC 解释）
T0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
ROWS_TS = [T0, T0 + timedelta(minutes=30), T0 + timedelta(minutes=60)]


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM obs_log WHERE msg LIKE ?", ("%" + MARK + "%",))
            c.execute("DELETE FROM grape_t_plugin_call_logs WHERE plugin LIKE ?", (MARK + "-%",))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
        except Exception:
            pass
        db.commit()


def _grant(repo_key):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (UID, repo_key, owner, name))
        db.commit()


def _user():
    return {"id": UID, "username": "u9963", "org_id": 0, "org_role": "owner"}


@pytest.fixture(autouse=True)
def _setup():
    _clean()
    yield
    _clean()


def _seed_logs():
    lg.ingest([
        {"ts": t.isoformat(), "level": "ERROR", "source": MARK + "s",
         "repo_key": REPO, "msg": f"{MARK} r{i}"}
        for i, t in enumerate(ROWS_TS)
    ])


def _seed_calls():
    pa.ingest([
        {"ts": t.isoformat(), "plugin": MARK + f"-p{i % 2}", "command": "run",
         "adapter": "http", "duration_ms": 10, "exit_code": 0, "outcome": "success",
         "runtime_id": 63, "task_id": f"t_6936{i}", "repo_key": REPO, "error_json": ""}
        for i, t in enumerate(ROWS_TS)
    ])


# ---------------------------------------------------------------- helper 契约

def test_normalize_bound_offset_forms_equivalent():
    # 同一刻三种写法 → 同一 UTC ISO；无偏移在 sqlite 测试后端下按 UTC 解释
    z = "2026-12-15T12:01:06+00:00"
    assert normalize_bound("2026-12-15T20:01:06+08:00", "since") == z
    assert normalize_bound("2026-12-15T07:01:06-05:00", "since") == z
    assert normalize_bound("2026-12-15T12:01:06Z", "since") == z
    assert normalize_bound("2026-12-15 12:01:06", "since") == z
    assert normalize_bound("2026-12-15T12:01:06", "since") == z
    # 空输入 → None
    assert normalize_bound("", "since") is None
    assert normalize_bound(None, "until") is None


def test_normalize_bound_relative_and_invalid():
    now = datetime.now(timezone.utc)
    s = normalize_bound("1h", "since")
    got = datetime.fromisoformat(s)
    assert timedelta(seconds=3590) < now - got < timedelta(seconds=3610)
    _m = datetime.fromisoformat(normalize_bound("30m", "since"))
    assert timedelta(seconds=1795) < now - _m < timedelta(seconds=1805)
    assert normalize_bound("7d", "since") is not None
    with pytest.raises(InvalidTimeRange):
        normalize_bound("not-a-time", "since")
    with pytest.raises(InvalidTimeRange):
        normalize_bound("1y", "until")


def test_resolve_window_returns_utc_pair():
    since, until = resolve_window("2026-12-15T20:00:00+08:00", "2026-12-15 13:00:00")
    assert since == "2026-12-15T12:00:00+00:00"
    assert until == "2026-12-15T13:00:00+00:00"


# ---------------------------------------------------------------- obs logs 读侧

def test_logs_same_instant_local_and_utc_identical():
    _grant(REPO)
    _seed_logs()
    # 窗口取中间一行（12:30Z）：+08:00 写法与 Z 写法必须同 total/items
    local = lg.query(_user(), since="2026-12-15T20:15:00+08:00",
                     until="2026-12-15T20:45:00+08:00")
    utc = lg.query(_user(), since="2026-12-15T12:15:00Z",
                   until="2026-12-15T12:45:00Z")
    assert local["total"] == 1 and utc["total"] == 1
    assert [i["id"] for i in local["items"]] == [i["id"] for i in utc["items"]]
    assert local["since"] == "2026-12-15T12:15:00+00:00"
    assert local["until"] == "2026-12-15T12:45:00+00:00"
    # -05:00 / 无偏移同样等价
    neg = lg.query(_user(), since="2026-12-15T07:15:00-05:00",
                   until="2026-12-15T07:45:00-05:00")
    naive = lg.query(_user(), since="2026-12-15 12:15:00", until="2026-12-15 12:45:00")
    assert neg["total"] == 1 and naive["total"] == 1
    assert neg["items"][0]["id"] == utc["items"][0]["id"] == naive["items"][0]["id"]


def test_logs_relative_window_resolves_recent_rows():
    _grant(REPO)
    now = datetime.now(timezone.utc)
    lg.ingest([
        {"ts": (now - timedelta(minutes=30)).isoformat(), "level": "ERROR",
         "source": MARK + "r", "repo_key": REPO, "msg": f"{MARK} recent"},
        {"ts": (now - timedelta(hours=3)).isoformat(), "level": "ERROR",
         "source": MARK + "r", "repo_key": REPO, "msg": f"{MARK} old"},
    ])
    res = lg.query(_user(), since="1h")
    assert res["total"] == 1 and res["items"][0]["msg"].endswith("recent")
    assert res["since"] is not None and res["since"].endswith("+00:00")
    # until 相对时间同样按 now−时长收口（#5039：不再当字面串返回全量）
    res2 = lg.query(_user(), until="1h")
    assert res2["total"] == 1 and res2["items"][0]["msg"].endswith("old")


def test_logs_zero_total_carries_effective_window():
    _grant(REPO)
    _seed_logs()
    res = lg.query(_user(), since="2026-12-15T20:05:00+08:00",
                   until="2026-12-15T20:10:00+08:00")
    assert res["total"] == 0 and res["items"] == []
    assert res["since"] == "2026-12-15T12:05:00+00:00"
    assert res["until"] == "2026-12-15T12:10:00+00:00"
    assert res["scoped_repos"] >= 1


def test_logs_invalid_window_raises():
    _grant(REPO)
    _seed_logs()
    with pytest.raises(InvalidTimeRange):
        lg.query(_user(), since="昨天")
    with pytest.raises(InvalidTimeRange):
        lg.query(_user(), until="forever")


# ---------------------------------------------------------------- plugin-calls 读侧

def test_plugin_calls_same_instant_local_and_utc_identical():
    _grant(REPO)
    _seed_calls()
    local = pa.query(_user(), since="2026-12-15T20:15:00+08:00",
                     until="2026-12-15T20:45:00+08:00")
    utc = pa.query(_user(), since="2026-12-15T12:15:00Z",
                   until="2026-12-15T12:45:00Z")
    assert local["total"] == 1 and utc["total"] == 1
    assert [i["id"] for i in local["items"]] == [i["id"] for i in utc["items"]]
    assert local["since"] == "2026-12-15T12:15:00+00:00"
    neg = pa.query(_user(), since="2026-12-15T07:15:00-05:00",
                   until="2026-12-15T07:45:00-05:00")
    assert neg["total"] == 1 and neg["items"][0]["id"] == utc["items"][0]["id"]


def test_plugin_calls_relative_window():
    _grant(REPO)
    now = datetime.now(timezone.utc)
    pa.ingest([
        {"ts": (now - timedelta(minutes=30)).isoformat(), "plugin": MARK + "-now",
         "command": "run", "adapter": "http", "duration_ms": 5, "exit_code": 0,
         "outcome": "success", "runtime_id": 63, "task_id": "t_6936r",
         "repo_key": REPO, "error_json": ""},
    ])
    res = pa.query(_user(), since="1h")
    assert res["total"] == 1 and res["items"][0]["plugin"] == MARK + "-now"


def test_plugin_calls_invalid_window_raises():
    _grant(REPO)
    _seed_calls()
    with pytest.raises(InvalidTimeRange):
        pa.query(_user(), since="not-a-time")


# ---------------------------------------------------------------- 路由 400 契约

def test_routes_invalid_window_returns_400():
    from fastapi.testclient import TestClient
    from src.api.deps import require_org_member
    from src.api.main import app

    _grant(REPO)
    app.dependency_overrides[require_org_member] = _user
    try:
        with TestClient(app) as cli:
            for path, params in (
                ("/api/obs/logs", {"since": "not-a-time"}),
                ("/api/obs/logs", {"until": "1y"}),
                ("/api/obs/plugin-calls", {"since": "昨天"}),
            ):
                r = cli.get(path, params=params)
                assert r.status_code == 400, (path, params, r.text)
                assert "since" in r.text or "until" in r.text
            # 合法带偏移窗口仍 200（路由直通归一）
            r = cli.get("/api/obs/logs",
                        params={"since": "2026-12-15T20:00:00+08:00",
                                "until": "2026-12-15T21:00:00+08:00"})
            assert r.status_code == 200, r.text
            assert r.json()["since"].endswith("+00:00")
    finally:
        app.dependency_overrides.pop(require_org_member, None)
