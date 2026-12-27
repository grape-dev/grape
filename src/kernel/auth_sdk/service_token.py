from __future__ import annotations

import hmac
import hashlib
import os
import time

SERVICE_SECRET = os.environ.get("GRAPE_SERVICE_SECRET", "")

TOKEN_TTL = 60

CLOCK_SKEW = 5

PERSIST_SCOPE = "persist"


def _parse_scope(scope) -> tuple[str, bool]:
    value = str(scope or "").strip().lower()
    if not value:
        return "", True
    if "." in value:
        return "", False
    return value, True


def generate_service_token(
    service_name: str,
    target_service: str = "",
    scope: str = "",
) -> str:
    if not SERVICE_SECRET:
        if os.environ.get("GRAPE_MODE", "").strip().lower() == "cluster":
            from src.kernel.config import log
            log.warning(
                "generate_service_token called in cluster mode but "
                "GRAPE_SERVICE_SECRET not set; returning empty token "
                "(requests will be rejected by InternalAuthMiddleware)"
            )
        return ""
    ts = str(int(time.time()))
    sc, valid = _parse_scope(scope)
    if not valid:
        return ""
    if sc:
        payload = f"{service_name}.{target_service}.{sc}.{ts}"
    else:
        payload = f"{service_name}.{target_service}.{ts}"
    sig = hmac.new(
        SERVICE_SECRET.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return f"{payload}.{sig}"


def verify_service_token(
    token: str,
    expected_target: str = "",
    expected_scope: str = "",
) -> bool:
    if not SERVICE_SECRET:
        return True
    if not token:
        return False
    parts = token.split(".")
    if len(parts) == 4:
        source, target, ts_str, sig = parts
        scope = ""
    elif len(parts) == 5:
        source, target, scope, ts_str, sig = parts
    else:
        return False
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    age = time.time() - ts
    if age > TOKEN_TTL or age < -CLOCK_SKEW:
        return False
    if expected_target and target != expected_target:
        return False
    want_scope, valid_scope = _parse_scope(expected_scope)
    if not valid_scope:
        return False
    if want_scope and scope != want_scope:
        return False
    if scope and not want_scope:
        return False
    if scope:
        payload = f"{source}.{target}.{scope}.{ts_str}"
    else:
        payload = f"{source}.{target}.{ts_str}"
    expected_sig = hmac.new(
        SERVICE_SECRET.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def generate_persist_service_token(service_name: str = "sre") -> str:
    return generate_service_token(service_name, scope=PERSIST_SCOPE)


def verify_persist_service_token(token: str) -> bool:
    return verify_service_token(token, expected_scope=PERSIST_SCOPE)
