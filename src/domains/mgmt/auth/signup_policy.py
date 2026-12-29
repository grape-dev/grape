from src.kernel.config import log
from src.kernel.config import _is_login_whitelist_enabled, is_user_allowed
from src.kernel.session_manager import db, db_lock

BETA_APPLY_URL = "/beta-apply"

SIGNUP_DECISION_ALLOWED = "allowed"
SIGNUP_DECISION_SIGNUP_CLOSED = "signup_closed"
SIGNUP_DECISION_EMAIL_NOT_ALLOWED = "email_not_allowed"
SIGNUP_DECISION_POLICY_UNAVAILABLE = "policy_unavailable"

SIGNUP_MODE_OPEN = "open"
SIGNUP_MODE_WHITELIST = "whitelist"
SIGNUP_MODE_CLOSED = "closed"
SIGNUP_MODE_UNKNOWN = "unknown"


def _get_whitelist_emails() -> "set[str] | None":
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT value FROM signup_whitelist WHERE type='email'")
            return {row[0].lower() for row in c.fetchall()}
    except Exception as e:
        log.warning(f"Get whitelist emails failed: {e}")
        return None


def _get_whitelist_domains() -> "set[str] | None":
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT value FROM signup_whitelist WHERE type='domain'")
            return {row[0].lower().lstrip("@") for row in c.fetchall()}
    except Exception as e:
        log.warning(f"Get whitelist domains failed: {e}")
        return None


def _read_allow_signup() -> "bool | None":
    try:
        from src.domains.mgmt.user.db import get_meta_value
        val = get_meta_value("allow_signup")
        if val is None or val == "":
            return False
        return val in ("true", "1", "yes")
    except Exception as e:
        log.warning(f"Read allow_signup failed: {e}")
        return None


def _is_allow_signup() -> bool:
    return bool(_read_allow_signup())


def _signup_decision_result(decision: str, mode: str) -> dict:
    return {"decision": decision, "mode": mode}


def _valid_email(email: str) -> bool:
    e = (email or "").strip().lower()
    return bool(e) and "@" in e


def get_signup_mode() -> str:
    email_whitelist = _get_whitelist_emails()
    domain_whitelist = _get_whitelist_domains()
    if email_whitelist is None or domain_whitelist is None:
        return SIGNUP_MODE_UNKNOWN
    if email_whitelist or domain_whitelist:
        return SIGNUP_MODE_WHITELIST
    allow = _read_allow_signup()
    if allow is None:
        return SIGNUP_MODE_UNKNOWN
    return SIGNUP_MODE_OPEN if allow else SIGNUP_MODE_CLOSED


def evaluate_signup_policy(email: str) -> dict:
    email_whitelist = _get_whitelist_emails()
    domain_whitelist = _get_whitelist_domains()
    if email_whitelist is None or domain_whitelist is None:
        return _signup_decision_result(
            SIGNUP_DECISION_POLICY_UNAVAILABLE, SIGNUP_MODE_UNKNOWN
        )

    e = (email or "").strip().lower()
    has_whitelist = bool(email_whitelist or domain_whitelist)
    if has_whitelist:
        if _valid_email(e) and (
            e in email_whitelist or e.split("@", 1)[1] in domain_whitelist
        ):
            return _signup_decision_result(
                SIGNUP_DECISION_ALLOWED, SIGNUP_MODE_WHITELIST
            )
        return _signup_decision_result(
            SIGNUP_DECISION_EMAIL_NOT_ALLOWED, SIGNUP_MODE_WHITELIST
        )

    allow = _read_allow_signup()
    if allow is None:
        return _signup_decision_result(
            SIGNUP_DECISION_POLICY_UNAVAILABLE, SIGNUP_MODE_UNKNOWN
        )
    if not allow:
        return _signup_decision_result(
            SIGNUP_DECISION_SIGNUP_CLOSED, SIGNUP_MODE_CLOSED
        )
    if not _valid_email(e):
        return _signup_decision_result(
            SIGNUP_DECISION_EMAIL_NOT_ALLOWED, SIGNUP_MODE_OPEN
        )
    return _signup_decision_result(SIGNUP_DECISION_ALLOWED, SIGNUP_MODE_OPEN)


def evaluate_oauth_signup_policy(email: str, email_verified: bool = False) -> dict:
    email_whitelist = _get_whitelist_emails()
    domain_whitelist = _get_whitelist_domains()
    if email_whitelist is None or domain_whitelist is None:
        return _signup_decision_result(
            SIGNUP_DECISION_POLICY_UNAVAILABLE, SIGNUP_MODE_UNKNOWN
        )

    e = (email or "").strip().lower()
    if email_whitelist or domain_whitelist:
        if (
            e
            and email_verified
            and _valid_email(e)
            and (e in email_whitelist or e.split("@", 1)[1] in domain_whitelist)
        ):
            return _signup_decision_result(
                SIGNUP_DECISION_ALLOWED, SIGNUP_MODE_WHITELIST
            )
        return _signup_decision_result(
            SIGNUP_DECISION_EMAIL_NOT_ALLOWED, SIGNUP_MODE_WHITELIST
        )

    allow = _read_allow_signup()
    if allow is None:
        return _signup_decision_result(
            SIGNUP_DECISION_POLICY_UNAVAILABLE, SIGNUP_MODE_UNKNOWN
        )
    if not allow:
        return _signup_decision_result(
            SIGNUP_DECISION_SIGNUP_CLOSED, SIGNUP_MODE_CLOSED
        )
    return _signup_decision_result(SIGNUP_DECISION_ALLOWED, SIGNUP_MODE_OPEN)


def check_oauth_signup_allowed(email: str, email_verified: bool = False) -> bool:
    return (
        evaluate_oauth_signup_policy(email, email_verified)["decision"]
        == SIGNUP_DECISION_ALLOWED
    )


def check_signup_allowed(email: str) -> bool:
    return evaluate_signup_policy(email)["decision"] == SIGNUP_DECISION_ALLOWED


def _signup_whitelist_match(email: str) -> "bool | None":
    e = (email or "").strip().lower()
    email_whitelist = _get_whitelist_emails()
    domain_whitelist = _get_whitelist_domains()
    if email_whitelist is None or domain_whitelist is None:
        return None
    if e and "@" in e:
        if e in email_whitelist:
            return True
        if e.split("@", 1)[1] in domain_whitelist:
            return True
    if not email_whitelist and not domain_whitelist:
        return True
    return False


def check_beta_eligibility(account: dict, identities: "list[dict] | None" = None) -> dict:
    created_by_oauth = int((account or {}).get("created_by_oauth") or 0)
    is_self_registered = created_by_oauth == 0
    result = {
        "is_self_registered": is_self_registered,
        "whitelisted": False,
        "apply_url": BETA_APPLY_URL,
    }
    try:
        if _is_login_whitelist_enabled():
            if identities is None:
                log.warning(
                    "check_beta_eligibility identities unavailable — treat as whitelisted"
                )
                result["whitelisted"] = True
                return result
            matched = False
            for ident in identities:
                provider = (ident or {}).get("provider", "")
                login = (ident or {}).get("external_login", "")
                if provider and login and is_user_allowed(provider, login):
                    matched = True
                    break
            result["whitelisted"] = matched
            return result
        matched = _signup_whitelist_match((account or {}).get("email", ""))
        result["whitelisted"] = True if matched is None else matched
        return result
    except Exception as e:
        log.warning(f"check_beta_eligibility failed: {e}")
        result["whitelisted"] = True
        return result


def is_beta_whitelisted_user(user: dict) -> bool:
    try:
        from src.domains.mgmt.auth.grape_account_db import (
            get_grape_account_by_username, get_user_identities,
        )
        acc = get_grape_account_by_username(user.get("username", ""), strict=True)
        if acc is None:
            log.warning("is_beta_whitelisted_user: account not found — fail-open")
            return True
        identities = get_user_identities(user["id"], strict=True)
    except Exception as e:
        log.warning(f"is_beta_whitelisted_user read failed ({type(e).__name__}) — fail-open")
        return True
    return bool(check_beta_eligibility(acc, identities).get("whitelisted"))
