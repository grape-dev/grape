
import random
import time

from src.kernel.config import log

from src.kernel.session_manager import db, db_lock

from src.domains.mgmt.auth.email_service import (
    SendOutcome,
    get_email_service,
    is_dev_verification_code,
)

from src.domains.mgmt.auth.send_guard import get_send_guard

from src.domains.mgmt.auth import verification_code as _vo
from src.domains.mgmt.auth.verification_store import (
    VerificationCodeStore,
    VerificationStoreError,
)

CODE_TTL = 600

CODE_LENGTH = _vo.CODE_LENGTH

MAX_ATTEMPTS = 5

SEND_INTERVAL = 60

MAX_SEND_PER_WINDOW = 3

MAX_IP_PER_WINDOW = 5

WINDOW_SECONDS = 600

SHADOW_MAX_AGE = 3600

CLEANUP_PROBABILITY = 0.1

SCENES = frozenset({
    "register",
    "reset_password",
    "set_password",
    "change_email",
    "change_email_confirm",
    "unlock_account",
    "delete_account",
    "oauth_associate",
    "beta_apply",
})



def _connection():
    return db, db_lock


_store = VerificationCodeStore(_connection)



def generate_code() -> str:
    return _vo.generate()


def _hash_input(code: str, target: str = "") -> str:
    return _vo.VerificationCode(code, target).hmac_input()


def _hmac_digest(secret: str, code: str, target: str = "") -> str:
    return _vo.VerificationCode(code, target).digest(secret)


def _hash_code(code: str, target: str = "") -> str:
    return _vo.VerificationCode(code, target).digest_with_signing_secret()


def _stored_hash(code: str, target: str = "") -> str:
    return _vo.VerificationCode(code, target).stored_hash


def _match_stored_hash(stored: str, code: str, target: str = "") -> bool:
    return _vo.VerificationCode.matches(stored, code, target)


def _utc_str(ts: float) -> str:
    return _vo.utc_str(ts)


def _parse_utc_str(s: str) -> float:
    return _vo.parse_utc(s)


def _now_str() -> str:
    return _vo.now_str()


def _expires_str(ttl: float = CODE_TTL) -> str:
    return _vo.expires_str(ttl)



def _count_recent_sends(email: str, window: int = WINDOW_SECONDS, scene: str = "") -> int:
    since = _utc_str(time.time() - window)
    try:
        return _store.count_sends_since(email, scene, since)
    except VerificationStoreError:
        return MAX_SEND_PER_WINDOW + 1


def _count_recent_ip_requests(ip: str, window: int = WINDOW_SECONDS) -> int:
    if not ip:
        return 0
    since = _utc_str(time.time() - window)
    try:
        return _store.count_ip_since(ip, since)
    except VerificationStoreError:
        return MAX_IP_PER_WINDOW + 1


def _last_send_time(email: str, scene: str) -> float:
    try:
        created_at = _store.last_created_at(email, scene)
    except VerificationStoreError:
        return time.time()
    if not created_at:
        return 0.0
    try:
        return _parse_utc_str(created_at)
    except Exception:
        return time.time()


def _write_shadow_record(rl_key: str, scene: str, ip: str) -> None:
    try:
        _store.insert_shadow(rl_key, scene, ip, _now_str())
    except VerificationStoreError as e:
        log.warning(f"check_rate_limit shadow record failed (scene={scene}): {e}")


def _mark_all_used(email: str, scene: str) -> bool:
    try:
        return _store.mark_all_used(email, scene)
    except VerificationStoreError as e:
        log.warning(f"Mark all verification codes used failed: {e}")
        return False


def _mark_used(vc_id: int) -> bool:
    try:
        return _store.mark_used(vc_id)
    except VerificationStoreError as e:
        log.warning(f"Mark verification code used failed: {e}")
        return False


def _increment_attempts(vc_id: int, current_attempts: int = 0) -> None:
    try:
        _store.increment_attempts(vc_id, MAX_ATTEMPTS)
    except VerificationStoreError as e:
        log.warning(f"Increment attempts failed: {e}")


def _cleanup_expired() -> None:
    if random.random() > CLEANUP_PROBABILITY:
        return
    try:
        now = _now_str()
        shadow_cutoff = _utc_str(time.time() - SHADOW_MAX_AGE)
        _store.purge_expired(now, shadow_cutoff)
    except Exception:
        pass



def _rate_limit_rejection(rl_key: str, scene: str, ip: str = ""):
    now = time.time()

    last = _last_send_time(rl_key, scene)
    if last and (now - last) < SEND_INTERVAL:
        remaining = int(SEND_INTERVAL - (now - last))
        return {"ok": False, "error_code": "RATE_LIMITED", "retry_after": remaining,
                "message": f"请 {remaining} 秒后再试"}

    recent = _count_recent_sends(rl_key, scene=scene)
    if recent >= MAX_SEND_PER_WINDOW:
        return {"ok": False, "error_code": "RATE_LIMITED",
                "retry_after": WINDOW_SECONDS,
                "message": "请求过于频繁，请稍后再试"}

    if ip:
        ip_count = _count_recent_ip_requests(ip)
        if ip_count >= MAX_IP_PER_WINDOW:
            return {"ok": False, "error_code": "IP_LIMITED",
                    "message": "当前网络请求过于频繁，请稍后再试"}

    return None


def check_rate_limit(rl_key: str, scene: str, ip: str = "") -> dict:
    rl_key = (rl_key or "").lower().strip()
    if scene not in SCENES:
        return {"ok": False, "message": f"无效的验证码场景: {scene}"}

    rejection = _rate_limit_rejection(rl_key, scene, ip)
    if rejection is not None:
        return rejection

    _write_shadow_record(rl_key, scene, ip)

    return {"ok": True, "message": "OK"}


def count_sends(key: str, scene: str, window_seconds: int = WINDOW_SECONDS) -> int:
    key = (key or "").lower().strip()
    since = _utc_str(time.time() - window_seconds)
    try:
        return _store.count_sends_since(key, scene, since)
    except VerificationStoreError as e:
        log.warning(f"count_sends failed (scene={scene}): {e}")
        return 10 ** 6



SEND_RATE_LIMIT_CODES = frozenset({"RATE_LIMITED", "IP_LIMITED"})

def send_failure_status(verdict: dict) -> int:
    code = (verdict or {}).get("error_code") or "CODE_SEND_FAILED"
    return 429 if code in SEND_RATE_LIMIT_CODES else 503


def send_failure_reason(verdict: dict) -> str:
    code = (verdict or {}).get("error_code") or "CODE_SEND_FAILED"
    if code in SEND_RATE_LIMIT_CODES:
        return "rate_limited"
    if code == "CODE_STORE_FAILED":
        return "store_unavailable"
    return "upstream_unavailable"


def send_failure_retry_after(verdict: dict) -> int:
    """客户端应等待的秒数：verdict 显式 ``retry_after`` 优先。

    5xx 无显式值时取 ``DEFAULT_RETRY_AFTER_SECONDS``（可重试契约）；429 只透传限流器
    给出的窗口（限流器未给则 0，行为与既有 ``detail.retry_after`` 一致）。
    """
    verdict = verdict or {}
    explicit = verdict.get("retry_after")
    if explicit:
        try:
            return max(0, int(explicit))
        except (TypeError, ValueError):
            pass
    return 0 if send_failure_status(verdict) == 429 else DEFAULT_RETRY_AFTER_SECONDS


def send_failure_detail(verdict: dict) -> dict:
    """发码失败的响应体（状态码 / error_code / message；429 附 ``retry_after``）。"""
    verdict = verdict or {}
    status = send_failure_status(verdict)
    detail = {
        "code": status,
        "error_code": verdict.get("error_code") or "CODE_SEND_FAILED",
        "message": verdict.get("message") or _DEFAULT_FAILURE_MESSAGES.get(status, ""),
    }
    if status == 429:
        retry_after = send_failure_retry_after(verdict)
        if retry_after:
            detail["retry_after"] = retry_after
    return detail


def send_failure_headers(verdict: dict) -> dict:
    """发码失败的响应头：5xx 必带 ``Retry-After``，429 有窗口时同样带上。"""
    retry_after = send_failure_retry_after(verdict)
    if retry_after <= 0:
        return {}
    return {"Retry-After": str(retry_after)}


def send_failure_response(verdict: dict) -> tuple[int, dict, dict]:
    """发码失败的唯一构造入口：``(status, detail, headers)``。

    所有发码入口（beta-apply / auth / change-email）都从这里取，同一 error_code 因此
    必然同状态码——路由层各留一份映射表时，``CODE_SEND_FAILED`` 会一边 502 一边 503。
    """
    return (send_failure_status(verdict), send_failure_detail(verdict),
            send_failure_headers(verdict))


def _log_send_failure(scene: str, verdict: dict, outcome) -> None:
    """发信失败的结构化日志（Issue #7042）。

    只打印排查必需的字段：scene / error_code / reason / provider / downstream_status /
    异常类型。收件邮箱与 provider 响应原文都不进日志——前者是客户端可控明文，后者可能
    夹带凭据与配额细节。
    """
    log.warning(
        "verification send-code failed: scene=%s error_code=%s reason=%s provider=%s "
        "downstream_status=%s exception=%s",
        scene,
        (verdict or {}).get("error_code") or "CODE_SEND_FAILED",
        send_failure_reason(verdict),
        getattr(outcome, "provider", "") or "unknown",
        getattr(outcome, "downstream_status", 0) or "unknown",
        getattr(outcome, "error_type", "") or "unknown",
    )


def send_code(email: str, scene: str, ip: str = "", rate_limit_key: str = "",
              target: str = "") -> dict:
    email = email.lower().strip()
    rl_key = (rate_limit_key or email).lower().strip()
    if scene not in SCENES:
        return {"ok": False, "message": f"无效的验证码场景: {scene}"}

    rejection = _rate_limit_rejection(rl_key, scene, ip)
    if rejection is not None:
        return rejection

    code = generate_code()
    code_hash = _stored_hash(code, target)
    expires = _expires_str()

    try:
        outcome = get_email_service().send_verification_code(email, code, scene)
        if not outcome:
            guard.release(False)
            failed = {"ok": False, "error_code": "CODE_SEND_FAILED",
                      "message": "验证码发送失败"}
            _log_send_failure(scene, failed, outcome)
            return failed
        guard.release(True)
    except RuntimeError as e:
        # provider 未配置属配置问题，不计入下游失败（中性结算，不推进熔断计数）
        guard.release(None)
        log.warning(f"Email service error: {e}")
        return {"ok": False, "message": str(e)}
    except Exception as e:
        guard.release(False)
        failed = {"ok": False, "error_code": "CODE_SEND_FAILED",
                  "message": "验证码发送失败"}
        _log_send_failure(scene, failed, SendOutcome(False, error_type=type(e).__name__))
        return failed

    try:
        _store.insert(rl_key, code_hash, scene, ip, expires, _now_str())
    except VerificationStoreError as e:
        log.warning(f"Store verification code failed (email already sent): {e}")
        return {
            "ok": False,
            "message": "验证码发送失败，请重试",
            "error_code": "CODE_STORE_FAILED",
        }

    _cleanup_expired()

    return {"ok": True, "message": "验证码已发送"}


def verify_code(email: str, scene: str, code: str, target: str = "",
                consume: bool = True) -> dict:
    email = email.lower().strip()

    if is_dev_verification_code(code):
        log.info(f"Dev verification code used for {email} (scene={scene})")
        from src.domains.mgmt.auth import audit as auth_audit
        auth_audit.log_audit("dev_verification_code_used",
                             detail={"email": auth_audit.mask_email(email), "scene": scene})
        return {"ok": True}

    try:
        rows = _store.active_rows(email, scene)
        if rows:
            had_any = True
        else:
            had_any = _store.has_any_code(email, scene)
    except VerificationStoreError as e:
        log.warning(f"Query verification code failed: {e}")
        return {"ok": False, "message": "验证码校验失败，请稍后重试",
                "error_code": "CODE_INVALID"}

    now = time.time()
    valid, expired = [], []
    for row in rows:
        try:
            exp_ts = _parse_utc_str(row[3])
        except Exception:
            expired.append(row)
            continue
        (valid if now <= exp_ts else expired).append(row)

    for row in valid:
        if _match_stored_hash(row[1], code, target):
            if not consume:
                return {"ok": True}
            if not _mark_all_used(email, scene):
                log.warning(f"Consume verification codes failed for {email} scene={scene}")
                return {"ok": False, "message": "验证码校验失败，请稍后重试",
                        "error_code": "CODE_INVALID"}
            return {"ok": True}

    if valid:
        for row in valid:
            _increment_attempts(row[0], row[2])
        return {"ok": False, "message": "验证码错误", "error_code": "CODE_INVALID"}

    if expired:
        _mark_all_used(email, scene)
        return {"ok": False, "message": "验证码已过期，请重新获取",
                "error_code": "CODE_EXPIRED"}

    if had_any:
        return {"ok": False, "message": "验证码已使用，请重新获取",
                "error_code": "CODE_USED"}

    return {"ok": False, "message": "验证码无效或已过期",
            "error_code": "CODE_NOT_FOUND"}