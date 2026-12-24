import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.domains.insight.observability import runtime_credential_rejects as rr
from src.domains.runtime.routes import runtime as rt

TOKEN = "rta_3751StaleWorkerCredential"
IP = "203.0.113.9"


def _req(path="/api/runtime/claim", method="POST", token=TOKEN, ip=IP, xff=None):
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    return Request({
        "type": "http", "method": method, "path": path, "headers": headers,
        "query_string": b"", "client": (ip, 43210), "server": ("testserver", 80),
        "scheme": "http",
    })


def _clean():
    rr.reset_sampling()
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_obs_runtime_credential_rejects")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'issue3751-%'")
        db.commit()


def _rows():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_fp, ip, method, path, reason, credential_id,"
                  " credential_status FROM grape_t_obs_runtime_credential_rejects ORDER BY id")
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


@pytest.fixture(autouse=True)
def _ledger():
    _clean()
    from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate
    auth_failure_gate.reset()
    yield
    rr.flush(timeout=2.0)
    _clean()
    auth_failure_gate.reset()


@pytest.fixture
def warnings(caplog):
    caplog.set_level("WARNING")
    return caplog


def test_unknown_credential_logs_diagnostics_and_records_row(warnings):
    with pytest.raises(HTTPException) as exc:
        rt._auth_credential(_req())
    assert exc.value.status_code == 401
    assert exc.value.detail["message"] == "runtime credential revoked or not found"

    row = _rows()[0]
    assert row["token_fp"] == rr.token_fingerprint(TOKEN)
    assert row["ip"] == IP
    assert row["method"] == "POST"
    assert row["path"] == "/api/runtime/claim"
    assert row["reason"] == "not_found"
    assert row["credential_id"] == 0
    assert row["credential_status"] == ""

    text = warnings.text
    assert "runtime credential rejected:" in text
    assert f"fp={row['token_fp']}" in text
    assert f"ip={IP}" in text
    assert "method=POST" in text
    assert "path=/api/runtime/claim" in text
    assert "cred_id=-" in text
    assert "status=none" in text
    assert "reason=not_found" in text
    assert TOKEN not in text, "明文 token 绝不进日志"
    assert TOKEN[:10] not in text, "明文前缀同样是凭据材料（#860）"


def test_inactive_credential_reports_id_and_status(warnings):
    import hashlib
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT INTO runtime_credentials (token_hash, name, status) VALUES (?,?,'revoked')",
            (hashlib.sha256(TOKEN.encode()).hexdigest(), "issue3751-stale"))
        db.commit()
        c = db.cursor()
        c.execute("SELECT id FROM runtime_credentials WHERE name='issue3751-stale'")
        cred_id = int(c.fetchone()[0])

    with pytest.raises(HTTPException) as exc:
        rt._auth_credential(_req())
    assert exc.value.status_code == 401

    row = _rows()[0]
    assert row["reason"] == "inactive", "行存在但 status!=active → inactive（不是 not_found）"
    assert row["credential_id"] == cred_id
    assert row["credential_status"] == "revoked"
    assert f"cred_id={cred_id}" in warnings.text
    assert "status=revoked" in warnings.text


def test_non_rta_prefix_is_recorded_as_bad_prefix(warnings):
    with pytest.raises(HTTPException) as exc:
        rt._auth_credential(_req(token="grape_user_session_token"))
    assert exc.value.status_code == 401
    assert exc.value.detail["message"] == "invalid runtime credential"
    row = _rows()[0]
    assert row["reason"] == "bad_prefix"
    assert "reason=bad_prefix" in warnings.text


def test_anonymous_request_is_not_ledgered(warnings):
    with pytest.raises(HTTPException) as exc:
        rt._auth_credential(_req(token=""))
    assert exc.value.status_code == 401
    assert _rows() == []
    assert "runtime credential rejected:" not in warnings.text


def test_require_credential_ctx_is_no_longer_silent(warnings):
    with pytest.raises(HTTPException) as exc:
        rt._require_credential_ctx(_req(path="/api/runtime/whoami", method="GET"))
    assert exc.value.status_code == 401
    row = _rows()[0]
    assert row["path"] == "/api/runtime/whoami"
    assert row["method"] == "GET"
    assert "runtime credential rejected:" in warnings.text
    assert "path=/api/runtime/whoami" in warnings.text


def test_repeated_same_dimension_warning_is_downsampled(warnings):
    for _ in range(5):
        with pytest.raises(HTTPException):
            rt._auth_credential(_req())
    assert warnings.text.count("runtime credential rejected:") == 1, warnings.text


def test_forged_xff_cannot_split_or_amplify_dimension(warnings):
    forged = "Z" * 64
    for i in range(10):
        with pytest.raises(HTTPException):
            rt._auth_credential(_req(xff=f"{forged}-tail-{i}"))
    rows = _rows()
    assert len(rows) == 1, rows
    assert rows[0]["ip"] == IP, "非受信 peer 的 XFF 必须整段丢弃，维度只认真实对端"
    assert warnings.text.count("runtime credential rejected:") == 1, warnings.text
    assert f"ip={IP}" in warnings.text and forged not in warnings.text


def test_ledger_failure_does_not_change_401(monkeypatch):
    import src.domains.insight.public as insight_public

    def _boom(**kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(insight_public, "record_runtime_credential_reject", _boom)
    with pytest.raises(HTTPException) as exc:
        rt._auth_credential(_req())
    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == 401


def test_throttle_escalation_feeds_fingerprint_into_summary(warnings, monkeypatch):
    from src.domains.runtime.routes.auth_failure_budget import auth_failure_gate

    monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "2")
    monkeypatch.setenv("RUNTIME_AUTH_FAIL_HOUR_LIMIT", "1000")
    codes = []
    for _ in range(3):
        with pytest.raises(HTTPException) as exc:
            rt._auth_credential(_req())
        codes.append(exc.value.status_code)
    assert codes == [401, 401, 429], codes

    text = warnings.text
    assert TOKEN[:10] not in text, "429 升级路径不得回落到明文前缀"
    assert TOKEN not in text

    ledger_dims = auth_failure_gate._states[IP].agg_prefixes
    assert ledger_dims == {rr.token_fingerprint(TOKEN)}, ledger_dims

    rows = _rows()
    assert rows, "升级路径仍必须落拒绝事实台账"
    assert rows[0]["token_fp"] == rr.token_fingerprint(TOKEN)


def test_ban_summary_keeps_fingerprint_not_token_prefix(warnings, monkeypatch):
    monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "1000")
    monkeypatch.setenv("RUNTIME_AUTH_FAIL_HOUR_LIMIT", "2")
    monkeypatch.setenv("RUNTIME_AUTH_BAN_SECONDS", "600")
    codes = []
    for _ in range(3):
        with pytest.raises(HTTPException) as exc:
            rt._auth_credential(_req())
        codes.append(exc.value.status_code)
    assert codes == [401, 401, 429], codes
    assert "Retry-After" in (exc.value.headers or {})

    text = warnings.text
    assert "action=ban" in text
    assert TOKEN[:10] not in text, "封禁摘要不得回落到明文前缀"
    assert TOKEN not in text
    assert f"prefixes={rr.token_fingerprint(TOKEN)}" in text

    rows = _rows()
    assert rows, "封禁路径仍必须落拒绝事实台账"
    assert rows[0]["token_fp"] == rr.token_fingerprint(TOKEN)


def test_ban_period_blocks_without_extra_ledger_rows(warnings, monkeypatch):
    monkeypatch.setenv("RUNTIME_AUTH_FAIL_MINUTE_LIMIT", "1000")
    monkeypatch.setenv("RUNTIME_AUTH_FAIL_HOUR_LIMIT", "1")
    for _ in range(2):
        with pytest.raises(HTTPException):
            rt._auth_credential(_req())
    rows_after_ban = len(_rows())
    with pytest.raises(HTTPException) as exc:
        rt._auth_credential(_req())
    assert exc.value.status_code == 429
    assert len(_rows()) == rows_after_ban
    assert TOKEN[:10] not in warnings.text
