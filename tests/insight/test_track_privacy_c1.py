import hashlib
import hmac

import pytest

from src.domains.insight.track import privacy, store, token

KEY = "unit-test-device-key-0123456789"
IP = "203.0.113.9"


@pytest.fixture(autouse=True)
def _configured_key(monkeypatch):
    monkeypatch.setenv("GRAPE_TRACK_DEVICE_KEY", KEY)
    privacy._digest.cache_clear()
    yield
    privacy._digest.cache_clear()


def test_digest_is_deterministic_pbkdf2_hex32():
    a = privacy.user_ref("user-1")
    assert a == privacy.user_ref("user-1"), "同值必须同摘要（去重/聚合依赖确定性）"
    assert len(a) == 32 and all(c in "0123456789abcdef" for c in a)
    assert privacy.user_ref("user-2") != a


def test_pbkdf2_instead_of_hmac():
    legacy = hmac.new(token.key_material("ip-hash"), IP.encode(), hashlib.sha256).hexdigest()[:16]
    assert privacy.ip_ref(IP) != legacy, "IP 必须走 PBKDF2，不能再是 HMAC 截断"
    assert len(privacy.ip_ref(IP)) == 16, "列宽 VARCHAR(16) 不变"


def test_build_row_stores_no_plaintext_identity():
    evt = {"event_id": "e-c1", "name": "config.save", "type": "action", "client_ts": 0}
    meta = {"app_id": "grape-dsh", "device_id": "dev-plain-123", "session_id": "s-1"}
    row = store.build_row(evt, meta, user_id="user-plain-abc", org_id="org-plain-xyz",
                          ip_hash=privacy.ip_ref(IP))
    text = "|".join(str(x) for x in row)
    for plain in ("user-plain-abc", "org-plain-xyz", "dev-plain-123"):
        assert plain not in text, f"{plain} 明文入库"
    assert len(str(row[7])) == 32, "user_id 列宽 32"
    assert len(str(row[8])) == 32, "org_id 列宽 32"
    assert len(str(row[9])) == 32, "device_id 伪名长度"


def test_fail_closed_without_key(monkeypatch):
    monkeypatch.delenv("GRAPE_TRACK_DEVICE_KEY", raising=False)
    privacy._digest.cache_clear()
    assert privacy.user_ref("any") == ""
    assert privacy.ip_ref(IP) == ""
