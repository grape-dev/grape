import hashlib
import secrets

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from src.domains.runtime.routes.auth_failure_budget import (AuthFailureBudget,
                                                            auth_failure_gate)
from src.domains.runtime.routes.runtime import _auth_failure_key
from src.kernel.session_manager import db, db_lock

T0 = 1_700_000_000.0


def _make_token(name="test_4347_cred"):
    token = "rta_" + secrets.token_urlsafe(32)
    with db_lock:
        db.cursor().execute(
            "INSERT INTO runtime_credentials (token_hash, name, scope) VALUES (?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), name, "global"))
        db.commit()
    return token


@pytest.fixture(autouse=True)
def _clean():
    with db_lock:
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_4347%'")
        db.commit()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM runtime_credentials WHERE name LIKE 'test_4347%'")
        db.commit()


@pytest.fixture
def client():
    return TestClient(__import__("src.api.main", fromlist=["app"]).app)


class TestGateMinuteBudget:
    def test_first_10_reject_then_429_threshold(self):
        gate = AuthFailureBudget()
        for i in range(10):
            out = gate.record_failure("1.1.1.1", "rta_AAAA", "/api/runtime/register", now=T0 + i)
            assert out.action == "reject"
        out = gate.record_failure("1.1.1.1", "rta_AAAA", "/api/runtime/register", now=T0 + 10)
        assert out.action == "throttle"
        assert 0 < out.retry_after <= 61
        out = gate.record_failure("1.1.1.1", "rta_AAAA", "/api/runtime/register", now=T0 + 61)
        assert out.action == "reject"
        assert gate.check_banned("1.1.1.1", now=T0 + 62) == 0

    def test_minute_threshold_env_overridable(self, monkeypatch):
        gate = AuthFailureBudget()
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "2")
        for i in range(2):
            out = gate.record_failure("9.9.9.9", "rta_X", "/e", now=T0 + i)
            assert out.action == "reject"
        out = gate.record_failure("9.9.9.9", "rta_X", "/e", now=T0 + 2)
        assert out.action == "throttle"


class TestGateHourBan:
    def test_hour_cumulative_bans_and_expires(self):
        gate = AuthFailureBudget()
        for m in range(10):
            for i in range(6):
                out = gate.record_failure("2.2.2.2", "rta_BBBB", "/api/runtime/heartbeat",
                                          now=T0 + m * 60 + i)
                assert out.action == "reject"
        out = gate.record_failure("2.2.2.2", "rta_BBBB", "/api/runtime/heartbeat", now=T0 + 620)
        assert out.action == "ban"
        assert out.retry_after == 600
        assert gate.check_banned("2.2.2.2", now=T0 + 621) > 0
        out = gate.record_failure("2.2.2.2", "rta_BBBB", "/api/runtime/heartbeat", now=T0 + 622)
        assert out.action == "ban"
        assert gate.check_banned("2.2.2.2", now=T0 + 622 + 601) == 0

    def test_hour_threshold_env_overridable(self, monkeypatch):
        gate = AuthFailureBudget()
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "3")
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_HOUR_LIMIT", "4")
        monkeypatch.setenv("RUNTIME_AUTH_BAN_SECONDS", "120")
        for ts in (T0, T0 + 1, T0 + 61, T0 + 62):
            out = gate.record_failure("8.8.8.8", "rta_Y", "/e", now=ts)
            assert out.action == "reject"
        out = gate.record_failure("8.8.8.8", "rta_Y", "/e", now=T0 + 121)
        assert out.action == "ban" and out.retry_after == 120
        assert gate.check_banned("8.8.8.8", now=T0 + 122) > 0
        assert gate.check_banned("8.8.8.8", now=T0 + 250) == 0


class TestGateLogAggregation:
    def test_one_summary_per_window_with_cumulative_count(self):
        gate = AuthFailureBudget()
        lines = []
        for i in range(5):
            out = gate.record_failure("3.3.3.3", "rta_C", "/api/runtime/register", now=T0 + i)
            if out.log_line:
                lines.append(out.log_line)
        assert len(lines) == 1
        assert "runtime credential rejected" in lines[0]
        out = gate.record_failure("3.3.3.3", "rta_C", "/api/runtime/claim", now=T0 + 61)
        assert out.log_line
        assert "window_count=5" in out.log_line
        assert "first=" in out.log_line and "last=" in out.log_line
        assert "/api/runtime/claim" in out.log_line and "/api/runtime/register" in out.log_line
        out = gate.record_failure("3.3.3.3", "rta_C", "/api/runtime/claim", now=T0 + 62)
        assert out.log_line == ""

    def test_ban_event_forces_visible_summary(self, monkeypatch):
        gate = AuthFailureBudget()
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "100")
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_HOUR_LIMIT", "5")
        out = gate.record_failure("5.5.5.5", "rta_D", "/e", now=T0)
        assert out.log_line != ""
        for i in range(4):
            out = gate.record_failure("5.5.5.5", "rta_D", "/e", now=T0 + 1 + i)
            assert out.log_line == ""
        out = gate.record_failure("5.5.5.5", "rta_D", "/e", now=T0 + 6)
        assert out.action == "ban"
        assert out.log_line != "" and "action=ban" in out.log_line
        assert "window_count=5" in out.log_line

    def test_per_ip_isolation(self):
        gate = AuthFailureBudget()
        for i in range(12):
            gate.record_failure("6.6.6.6", "rta_E", "/e", now=T0 + i)
        out = gate.record_failure("7.7.7.7", "rta_E", "/e", now=T0 + 12)
        assert out.action == "reject"
        assert out.log_line != ""


class TestRegister429Path:

    def test_register_429_after_minute_budget(self, client, monkeypatch):
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "3")
        bad = {"Authorization": "Bearer rta_" + "x" * 40}
        for _ in range(3):
            r = client.post("/api/runtime/register", headers=bad, json={"runtimes": []})
            assert r.status_code == 401
        r = client.post("/api/runtime/register", headers=bad, json={"runtimes": []})
        assert r.status_code == 429
        assert r.headers.get("Retry-After", "").isdigit()
        assert r.json().get("detail", {}).get("code") == 429

    def test_valid_credential_unaffected_by_budget(self, client, monkeypatch):
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "3")
        bad = {"Authorization": "Bearer rta_" + "x" * 40}
        for _ in range(4):
            client.post("/api/runtime/register", headers=bad, json={"runtimes": []})
        token = _make_token()
        r = client.post("/api/runtime/register",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"device_name": "ci-4347", "runtimes": [{"name": "opencode"}]})
        assert r.status_code == 200

    def test_ban_blocks_all_then_expires(self, client, monkeypatch):
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "3")
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_HOUR_LIMIT", "3")
        monkeypatch.setenv("RUNTIME_AUTH_BAN_SECONDS", "2")
        token = _make_token()
        bad = {"Authorization": "Bearer rta_" + "x" * 40}
        for _ in range(4):
            r = client.post("/api/runtime/register", headers=bad, json={"runtimes": []})
        assert r.status_code == 429
        r = client.post("/api/runtime/register",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"runtimes": []})
        assert r.status_code == 429
        assert r.headers.get("Retry-After", "").isdigit()
        import time as _time
        _time.sleep(2.5)
        r = client.post("/api/runtime/register",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"runtimes": [{"name": "opencode"}]})
        assert r.status_code == 200


class TestGateReset:
    def test_singleton_reset_clears_state(self):
        auth_failure_gate.record_failure("1.2.3.4", "rta_Z", "/e", now=T0)
        auth_failure_gate.reset()
        assert auth_failure_gate.check_banned("1.2.3.4", now=T0 + 1) == 0
        out = auth_failure_gate.record_failure("1.2.3.4", "rta_Z", "/e", now=T0 + 2)
        assert out.action == "reject"

def _fake_request(client_host: str, xff: str | None = None) -> Request:
    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    return Request({
        "type": "http", "method": "GET", "path": "/api/runtime/register",
        "query_string": b"", "headers": headers, "client": (client_host, 12345),
        "server": ("testserver", 80), "scheme": "http",
    })


class TestSecureBudgetKey:

    def test_untrusted_peer_ignores_forged_xff(self):
        assert _auth_failure_key(_fake_request("203.0.113.7", "9.9.9.9")) == "203.0.113.7"
        assert _auth_failure_key(_fake_request("203.0.113.7", "1.1.1.1")) == "203.0.113.7"

    def test_trusted_proxy_accepts_xff(self, monkeypatch):
        monkeypatch.setenv("TRUSTED_PROXY_IPS", "198.51.100.10")
        assert _auth_failure_key(_fake_request("198.51.100.10", "203.0.113.4")) == "203.0.113.4"
        assert _auth_failure_key(_fake_request("198.51.100.11", "203.0.113.4")) == "198.51.100.11"

    def test_loopback_default_trusted(self):
        assert _auth_failure_key(_fake_request("127.0.0.1", "198.51.100.8")) == "198.51.100.8"


class TestRetryAfterAlignment:
    def test_retry_after_matches_sliding_window_expiry(self):
        gate = AuthFailureBudget()
        for i in range(10):
            assert gate.record_failure("4.4.4.4", "rta_R", "/e", now=T0 + i).action == "reject"
        out = gate.record_failure("4.4.4.4", "rta_R", "/e", now=T0 + 10)
        assert out.action == "throttle"
        assert out.retry_after == 51
        after = gate.record_failure("4.4.4.4", "rta_R", "/e", now=T0 + 10 + out.retry_after)
        assert after.action == "reject"


class TestUnknownIpLogging:
    def test_empty_ip_logs_fixed_key_without_counting(self):
        gate = AuthFailureBudget()
        lines = []
        for i in range(5):
            out = gate.record_failure("", "rta_U", "/e", now=T0 + i)
            assert out.action == "reject" and out.retry_after == 0
            if out.log_line:
                lines.append(out.log_line)
        assert len(lines) == 1
        assert "runtime credential rejected" in lines[0]
        assert "ip=unknown" in lines[0]
        out = gate.record_failure("", "rta_U", "/e", now=T0 + 61)
        assert out.log_line != "" and "ip=unknown" in out.log_line


class TestForgedXffHttpPath:
    def test_rotating_xff_cannot_bypass_minute_budget(self, client, monkeypatch):
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "3")
        bad_token = "rta_" + "x" * 40
        for i in range(3):
            r = client.post("/api/runtime/register",
                            headers={"Authorization": f"Bearer {bad_token}",
                                     "X-Forwarded-For": f"198.51.100.{i + 10}"},
                            json={"runtimes": []})
            assert r.status_code == 401
        r = client.post("/api/runtime/register",
                        headers={"Authorization": f"Bearer {bad_token}",
                                 "X-Forwarded-For": "198.51.100.99"},
                        json={"runtimes": []})
        assert r.status_code == 429

    def test_forged_victim_ip_not_banned(self, client, monkeypatch):
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "100")
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_HOUR_LIMIT", "3")
        monkeypatch.setenv("RUNTIME_AUTH_BAN_SECONDS", "600")
        bad = {"Authorization": "Bearer rta_" + "x" * 40,
               "X-Forwarded-For": "203.0.113.9"}
        for _ in range(3):
            assert client.post("/api/runtime/register", headers=bad,
                               json={"runtimes": []}).status_code == 401
        token = _make_token()
        r = client.post("/api/runtime/register",
                        headers={"Authorization": f"Bearer {token}",
                                 "X-Forwarded-For": "203.0.113.9"},
                        json={"device_name": "ci-4347-xff", "runtimes": [{"name": "opencode"}]})
        assert r.status_code == 200


class TestWhoamiCtx429Path:
    def test_whoami_invalid_token_uses_budget(self, client, monkeypatch):
        monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "2")
        bad = {"Authorization": "Bearer rta_" + "y" * 40}
        for _ in range(2):
            assert client.get("/api/runtime/whoami", headers=bad).status_code == 401
        r = client.get("/api/runtime/whoami", headers=bad)
        assert r.status_code == 429
        assert r.headers.get("Retry-After", "").isdigit()
