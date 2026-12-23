"""UM-01：API Key 有效期存储与过期校验。"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat()


def test_permanent_and_future_keys_verify():
    from src.kernel.auth_sdk.auth_token import generate_api_token, verify_api_token

    uid = "um01-future"
    permanent = generate_api_token(uid, "permanent", valid_until=None)
    future = generate_api_token(uid, "future", valid_until=_iso(timedelta(days=30)))
    assert permanent and future
    assert verify_api_token(permanent["token"])["user_id"] == uid
    assert verify_api_token(future["token"])["valid_until"]


def test_expired_key_reports_explicit_error():
    from src.kernel.auth_sdk.auth_token import generate_api_token, verify_api_token

    token = generate_api_token("um01-expired", "expired", valid_until=_iso(timedelta(days=-1)))
    assert token
    info = verify_api_token(token["token"])
    assert info == {"error": "API_KEY_EXPIRED"}


def test_invalid_valid_until_is_rejected():
    from src.domains.mgmt.routes.settings import DEFAULT_API_KEY_TTL_DAYS, _normalize_api_key_expiry

    with pytest.raises(HTTPException) as exc:
        _normalize_api_key_expiry("not-a-date")
    assert exc.value.detail["error_code"] == "VALID_UNTIL_INVALID"
    default_expiry = _normalize_api_key_expiry("")
    assert default_expiry is not None
    dt = datetime.fromisoformat(default_expiry)
    expected = datetime.now(timezone.utc) + timedelta(days=DEFAULT_API_KEY_TTL_DAYS)
    assert abs((dt - expected).total_seconds()) < 60