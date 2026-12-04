"""A9 / C3 / CS8 回归：设备令牌绑定 grape 身份、签发留审计、catalog min/max 真执行。

架构守护 3.0 复审的三条整改，每条都以「外部可观察结果」断言：

- A9：``/device-token`` 必须有 grape 认证；令牌绑 ``device_id + app_id``，换 app 直接 401
- C3：签发落一条 ``device_token_issued`` 审计（不记令牌本身）
- CS8：catalog 里声明的 ``min/max`` 越界必须被拒，且拒收原因是固定枚举 ``enum_mismatch``
"""
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.domains.insight.migrations.track_obs_tables import ensure_track_tables
from src.domains.insight.track import privacy, routes, store, token
from src.domains.insight.track import validate as val
from src.kernel.session_manager import db, db_lock

APP_ID = "grape-dsh"


@pytest.fixture(scope="module", autouse=True)
def _schema():
    ensure_track_tables()


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("GRAPE_TRACK_DEVICE_KEY", "unit-test-key-0123456789")
    routes._buckets.clear()
    routes._devices_daily.clear()
    routes._sweep_at["ts"] = 0.0


def _authed_app(user: dict | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(routes.router)
    if user is not None:
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    return app


def _pageview(eid: str) -> dict:
    return {"event_id": eid, "name": "grape.panel.live", "type": "pageview",
            "ts": int(time.time() * 1000), "page": {"id": "panel"}}


# ── A9：签发必须带 grape 认证 ──────────────────────────────────
def test_device_token_requires_grape_auth():
    resp = TestClient(_authed_app()).post(
        "/api/track/device-token", json={"device_id": "dev-noauth"},
        headers={"x-grape-app": APP_ID})
    assert resp.status_code == 401, resp.text


def test_device_token_binds_app_and_is_audited(monkeypatch):
    monkeypatch.setattr(store.writer, "enqueue", lambda row: True)
    app = _authed_app({"id": "u-a9", "org_id": "o-a9", "token": "grape_a9"})
    device = "dev-a9-%d" % time.time_ns()
    resp = TestClient(app).post("/api/track/device-token", json={"device_id": device},
                                headers={"x-grape-app": APP_ID})
    assert resp.status_code == 200, resp.text
    issued = resp.json()["device_token"]

    ok, why, claims = token.verify(issued, device, APP_ID)
    assert ok and claims.get("a") == APP_ID, why
    # 换一个 app 用同一令牌 → 绑定不符
    bad, why2, _ = token.verify(issued, device, "other-app")
    assert not bad and why2 == "app_mismatch", why2

    # C3：审计表里有这一行，且不含令牌本身（C1：actor/device 落库为 PBKDF2 伪名）
    with db_lock:
        row = db.execute(
            "SELECT event_type, actor_user_id, app_id, device_id, detail_json, ip "
            "FROM grape_t_obs_track_audit WHERE device_id=?", (privacy.device_ref(device),)).fetchone()
    assert row and row[0] == "device_token_issued" and row[1] == privacy.user_ref("u-a9") and row[2] == APP_ID
    assert device not in str(row[3]), "审计里不能落明文 device_id"
    assert issued not in (row[4] or ""), "审计里不能落令牌本身"
    # C1：审计里的 ip 只许是空串或 HMAC 截断值（16 hex），绝不允许明文 IP
    ip = row[5] or ""
    assert ip == "" or (len(ip) == 16 and all(c in "0123456789abcdef" for c in ip)), ip
    assert ip not in ("127.0.0.1", "::1", "testclient"), "审计里不能落明文 IP"


def test_expired_device_token_rejected():
    issued = token.issue("dev-exp", APP_ID, "u-exp", ttl=-5)
    ok, why, _ = token.verify(issued, "dev-exp", APP_ID)
    assert not ok and why == "expired", why


# ── A9：匿名通道只认有效令牌 ──────────────────────────────────
def test_collect_anon_rejects_forged_token():
    body = {"device_token": "forged.not.a.token",
            "app": {"id": APP_ID, "version": "0.0.0"},
            "device": {"device_id": "dev-forged", "session_id": "s1"},
            "batch": [_pageview("e-forged")]}
    resp = TestClient(_authed_app()).post("/api/track/collect-anon", json=body,
                                         headers={"x-grape-app": APP_ID})
    assert resp.status_code == 401, resp.text
    assert resp.json()["code"] == "INVALID_DEVICE_TOKEN"


def test_collect_anon_rejects_app_mismatch(monkeypatch):
    monkeypatch.setattr(routes, "_queue_pressure", lambda: 0.0)
    monkeypatch.setattr(store.writer, "enqueue", lambda row: True)
    issued = token.issue("dev-mm", APP_ID, "u-mm")
    body = {"device_token": issued,
            "app": {"id": APP_ID, "version": "0.0.0"},
            "device": {"device_id": "dev-mm", "session_id": "s1"},
            "batch": [_pageview("e-mm")]}
    resp = TestClient(_authed_app()).post("/api/track/collect-anon", json=body,
                                         headers={"x-grape-app": "someone-else"})
    assert resp.status_code == 401, resp.text


# ── CS8：catalog 的 min/max 必须执行 ─────────────────────────
def test_props_min_max_enforced():
    # config.save.changed_fields 声明 min=0 / max=20
    bad = {"event_id": "e-range", "name": "config.save", "type": "action",
           "ts": int(time.time() * 1000), "props": {"changed_fields": 21, "ok": True}}
    evt, why = val.check_event(bad, anon=False)
    assert evt is None and val.normalize_reason(why) == "enum_mismatch", why

    good = {"event_id": "e-range2", "name": "config.save", "type": "action",
            "ts": int(time.time() * 1000), "props": {"changed_fields": 20, "ok": True}}
    evt2, why2 = val.check_event(good, anon=False)
    assert evt2 is not None and why2 is None, why2


def test_reject_reason_is_fixed_enum():
    """面板按枚举过滤，任何带键名拼接的 reason 都必须被收口。"""
    assert val.normalize_reason("bad_enum:node") == "enum_mismatch"
    assert val.normalize_reason("action_not_allowed_on_anon") == "not_allowed_on_anon"
    assert val.normalize_reason("something_we_never_defined") in val.REJECT_REASONS
    # 代码里实际会产出的原因全部落在枚举内
    for r in ("unknown_event", "bad_type", "page_id_required", "event_too_large",
              "clock_skew", "missing_event_id"):
        assert val.normalize_reason(r) in val.REJECT_REASONS