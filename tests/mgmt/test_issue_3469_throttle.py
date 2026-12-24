import calendar
import os
import time
import uuid

import pytest

from src.domains.mgmt.auth import login_throttle

_TS_FMT = "%Y-%m-%d %H:%M:%S"


@pytest.fixture(autouse=True)
def _tz_asia_shanghai():
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Shanghai"
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


@pytest.fixture(autouse=True)
def _clean_rows():
    yield
    db = login_throttle.db
    with login_throttle.db_lock:
        c = db.cursor()
        c.execute("DELETE FROM login_failures WHERE identifier LIKE 'issue3469%'")
        db.commit()


def _rows(identifier):
    with login_throttle.db_lock:
        c = login_throttle.db.cursor()
        c.execute(
            "SELECT created_at FROM login_failures WHERE identifier=? ORDER BY created_at ASC",
            (identifier,),
        )
        return [r[0] for r in c.fetchall()]


def _utc_ts(s):
    return calendar.timegm(time.strptime(s, _TS_FMT))


def test_account_lock_effective_in_cst():
    assert time.timezone == -8 * 3600 or time.altzone == -8 * 3600, "TZ 未切换到东八区"
    ident = "issue3469_acct_" + uuid.uuid4().hex[:8]
    ip = "203.0.113.11"

    for _ in range(login_throttle.ACCOUNT_LOCK_THRESHOLD):
        login_throttle.record_failure(ident, ip)

    res = login_throttle.check_throttle(ident, ip)
    assert res["allowed"] is False, f"东八区下账号锁定未生效（Issue #3469 B 回归）：{res}"
    assert res.get("locked") is True
    assert res["error_code"] == "ACCOUNT_LOCKED"
    assert res["retry_after"] > 0

    rows = _rows(ident)
    assert len(rows) == login_throttle.ACCOUNT_LOCK_THRESHOLD
    stored_ts = _utc_ts(rows[login_throttle.ACCOUNT_LOCK_THRESHOLD - 1])
    now = time.time()
    assert abs(stored_ts - now) < 120, f"created_at 不是 UTC 字符串：{rows[-1]}"

    lock_until = _utc_ts(rows[login_throttle.ACCOUNT_LOCK_THRESHOLD - 1]) \
        + login_throttle.ACCOUNT_LOCK_DURATION
    assert lock_until > now, (
        f"lock_until {lock_until} <= now {now}（按本地时区解析 UTC 串的错位未修）"
    )
    assert res["retry_after"] == int(lock_until - now)
    assert login_throttle.is_account_locked(ident) is True


def test_ip_lock_effective_in_cst():
    ip = "203.0.113." + str(200 + int(uuid.uuid4().hex[:2], 16) % 40)
    idents = [f"issue3469_ip_{uuid.uuid4().hex[:8]}_{i}"
              for i in range(login_throttle.IP_LOCK_THRESHOLD)]
    for ident in idents:
        login_throttle.record_failure(ident, ip)

    fresh = "issue3469_ip_fresh_" + uuid.uuid4().hex[:8]
    res = login_throttle.check_throttle(fresh, ip)
    assert res["allowed"] is False, f"东八区下 IP 锁定未生效（Issue #3469 B 回归）：{res}"
    assert res.get("ip_locked") is True
    assert res["retry_after"] > 0

    rows = _rows(idents[0])
    lock_until = _utc_ts(rows[-1]) + login_throttle.IP_LOCK_DURATION
    assert lock_until > time.time()


def _get_lock_until_legacy(identifier, is_ip=False):
    threshold = login_throttle.IP_LOCK_THRESHOLD if is_ip else login_throttle.ACCOUNT_LOCK_THRESHOLD
    duration = login_throttle.IP_LOCK_DURATION if is_ip else login_throttle.ACCOUNT_LOCK_DURATION
    window = login_throttle.IP_WINDOW if is_ip else login_throttle.ACCOUNT_WINDOW
    column = "ip" if is_ip else "identifier"
    with login_throttle.db_lock:
        c = login_throttle.db.cursor()
        c.execute(
            f"SELECT created_at FROM login_failures "
            f"WHERE {column}=? AND created_at>=? ORDER BY created_at ASC "
            f"LIMIT 1 OFFSET {threshold - 1}",
            (identifier, login_throttle._since_str(window)),
        )
        row = c.fetchone()
        if not row:
            return None
        return time.mktime(time.strptime(row[0], _TS_FMT)) + duration


def test_legacy_mktime_reproduces_the_bug(monkeypatch):
    ident = "issue3469_neg_" + uuid.uuid4().hex[:8]
    ip = "203.0.113.12"
    for _ in range(login_throttle.ACCOUNT_LOCK_THRESHOLD):
        login_throttle.record_failure(ident, ip)

    assert login_throttle.check_throttle(ident, ip)["allowed"] is False

    monkeypatch.setattr(login_throttle, "_get_lock_until", _get_lock_until_legacy)
    legacy_until = _get_lock_until_legacy(ident)
    assert legacy_until is not None
    assert legacy_until < time.time(), "旧实现应算出已过期的 lock_until"
    assert login_throttle.check_throttle(ident, ip)["allowed"] is True
