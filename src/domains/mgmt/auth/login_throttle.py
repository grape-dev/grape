import calendar
import time

from src.kernel.session_manager import db, db_lock
from src.kernel.config import log


ACCOUNT_LOCK_THRESHOLD = 5
ACCOUNT_LOCK_DURATION = 900
ACCOUNT_WINDOW = 300

IP_LOCK_THRESHOLD = 20
IP_LOCK_DURATION = 900
IP_WINDOW = 600


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _since_str(window: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - window))


def record_failure(identifier: str, ip: str) -> None:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO login_failures (identifier, ip, created_at) VALUES (?,?,?)",
                (identifier, ip, _now_str()),
            )
            db.commit()
    except Exception as e:
        log.warning(f"Record login failure failed: {e}")


def get_failure_count(identifier: str) -> int:
    try:
        since = _since_str(ACCOUNT_WINDOW)
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT COUNT(*) FROM login_failures "
                "WHERE identifier=? AND created_at>=?",
                (identifier, since),
            )
            return c.fetchone()[0]
    except Exception:
        return 0


def get_ip_failure_count(ip: str) -> int:
    try:
        since = _since_str(IP_WINDOW)
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT COUNT(*) FROM login_failures "
                "WHERE ip=? AND created_at>=?",
                (ip, since),
            )
            return c.fetchone()[0]
    except Exception:
        return 0


def check_throttle(identifier: str, ip: str) -> dict:
    ip_count = get_ip_failure_count(ip)
    if ip_count >= IP_LOCK_THRESHOLD:
        lock_until = _get_lock_until(ip, is_ip=True)
        if lock_until and time.time() < lock_until:
            remaining = int(lock_until - time.time())
            return {
                "allowed": False,
                "ip_locked": True,
                "error_code": "TOO_MANY_ATTEMPTS",
                "message": f"操作过于频繁，请 {remaining // 60 + 1} 分钟后再试",
                "retry_after": remaining,
            }

    account_count = get_failure_count(identifier)
    if account_count >= ACCOUNT_LOCK_THRESHOLD:
        lock_until = _get_lock_until(identifier, is_ip=False)
        if lock_until and time.time() < lock_until:
            remaining = int(lock_until - time.time())
            try:
                from src.domains.mgmt.auth.email_service import is_email_configured
                email_ok = is_email_configured()
            except Exception:
                email_ok = False
            lock_minutes = remaining // 60 + 1
            if email_ok:
                msg = f"出于安全保护，账号已临时锁定。请 {lock_minutes} 分钟后重试，或通过邮箱验证码立即解锁。"
            else:
                msg = f"出于安全保护，账号已临时锁定。请 {lock_minutes} 分钟后重试。"
            return {
                "allowed": False,
                "locked": True,
                "error_code": "ACCOUNT_LOCKED",
                "email_configured": email_ok,
                "message": msg,
                "retry_after": remaining,
            }

    return {"allowed": True}


def _get_lock_until(identifier: str, is_ip: bool = False) -> float:
    threshold = IP_LOCK_THRESHOLD if is_ip else ACCOUNT_LOCK_THRESHOLD
    duration = IP_LOCK_DURATION if is_ip else ACCOUNT_LOCK_DURATION
    window = IP_WINDOW if is_ip else ACCOUNT_WINDOW
    column = "ip" if is_ip else "identifier"

    try:
        with db_lock:
            c = db.cursor()
            since = _since_str(window)
            c.execute(
                f"SELECT created_at FROM login_failures "
                f"WHERE {column}=? AND created_at>=? ORDER BY created_at ASC "
                f"LIMIT 1 OFFSET {threshold - 1}",
                (identifier, since)
            )
            row = c.fetchone()
            if not row:
                return None
            lock_start = calendar.timegm(time.strptime(row[0], "%Y-%m-%d %H:%M:%S"))
            return lock_start + duration
    except Exception as e:
        log.warning(f"Get lock_until failed: {e}")
        return None


def clear_failures(identifier: str, ip: str = "") -> None:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM login_failures WHERE identifier=?",
                (identifier,),
            )
            db.commit()
    except Exception as e:
        log.warning(f"Clear login failures failed: {e}")


def is_account_locked(identifier: str) -> bool:
    count = get_failure_count(identifier)
    if count < ACCOUNT_LOCK_THRESHOLD:
        return False
    lock_until = _get_lock_until(identifier, is_ip=False)
    if lock_until and time.time() >= lock_until:
        return False
    return True


import collections

_oauth_ip_windows: dict[str, collections.deque] = {}
_oauth_ip_lock = __import__("threading").Lock()

OAUTH_LOGIN_LIMIT = 10
OAUTH_LOGIN_WINDOW = 60

OAUTH_EXCHANGE_LIMIT = 30
OAUTH_EXCHANGE_WINDOW = 60


def check_oauth_rate_limit(ip: str, limit: int, window: int) -> bool:
    if not ip:
        return True
    now = time.time()
    cutoff = now - window
    with _oauth_ip_lock:
        dq = _oauth_ip_windows.get(ip)
        if dq is None:
            dq = collections.deque()
            _oauth_ip_windows[ip] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True
