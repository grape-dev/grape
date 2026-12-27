from __future__ import annotations

import base64
import json
import time

from src.kernel.crypto import hmac_sha256 as _crypto_hmac_sha256

VERIFY_CREDENTIAL_TTL_S = 600.0

_VERIFY_PURPOSE = "beta_apply_verify:v1"

_used_token_ids: "dict[str, float]" = {}


def _sign(message: str) -> str:
    return _crypto_hmac_sha256(message, _VERIFY_PURPOSE)


def issue_verify_credential(provider: str, external_login: str) -> str:
    now = time.time()
    import secrets as _secrets
    token_id = _secrets.token_urlsafe(12)
    payload = {
        "v": 1,
        "id": token_id,
        "provider": provider,
        "login": external_login,
        "iat": now,
        "exp": now + VERIFY_CREDENTIAL_TTL_S,
    }
    body = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    sig = _sign(body)
    return f"{body}.{sig}"


def verify_credential(token: str, provider: str, external_login: str) -> tuple[bool, str]:
    try:
        from src.kernel.crypto import _get_key as _ck_key
        _ck_key()
    except Exception as e:
        from src.kernel.config import log as _klog
        _klog.error("beta-apply verify: crypto key unavailable: %s", e)
        return False, "crypto_unavailable"
    try:
        body, sig = str(token or "").rsplit(".", 1)
        expect = _sign(body)
        import hmac as _hmac
        if not _hmac.compare_digest(sig, expect):
            return False, "signature"
        payload = json.loads(base64.urlsafe_b64decode(body))
    except Exception:
        return False, "malformed"

    if int(payload.get("v", 0)) != 1:
        return False, "version"
    if float(payload.get("exp", 0)) < time.time():
        return False, "expired"
    if str(payload.get("provider") or "") != str(provider or ""):
        return False, "mismatch_provider"
    if str(payload.get("login") or "") != str(external_login or ""):
        return False, "mismatch_login"
    tid = str(payload.get("id") or "")
    if tid and tid in _used_token_ids:
        return False, "reused"
    return True, ""


def consume_credential(token: str) -> None:
    try:
        body, _ = str(token or "").rsplit(".", 1)
        payload = json.loads(base64.urlsafe_b64decode(body))
        tid = str(payload.get("id") or "")
        exp = float(payload.get("exp", 0))
        if tid:
            _used_token_ids[tid] = exp
    except Exception:
        return
    now = time.time()
    for _k in [k for k, v in _used_token_ids.items() if v < now]:
        _used_token_ids.pop(_k, None)
