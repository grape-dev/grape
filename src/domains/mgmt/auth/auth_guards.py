from __future__ import annotations

from fastapi import HTTPException

from src.kernel.config import log


class OAuthStateStore:

    COOKIE_NAME = "oauth_nonce"
    MAX_SLOTS = 5
    MAX_AGE = 600

    @classmethod
    def tokens(cls, request) -> "list[str]":
        raw = ""
        if request is not None:
            try:
                raw = request.cookies.get(cls.COOKIE_NAME, "") or ""
            except Exception:
                raw = ""
        return [t for t in raw.split(".") if t]

    @classmethod
    def _attrs(cls) -> dict:
        from src.kernel.security_config import is_production

        return {"max_age": cls.MAX_AGE, "httponly": True, "samesite": "lax",
                "secure": is_production(), "path": "/"}

    @classmethod
    def add(cls, response, request, nonce: str) -> None:
        if not nonce:
            return
        tokens = [t for t in cls.tokens(request) if t != nonce]
        tokens.append(nonce)
        tokens = tokens[-cls.MAX_SLOTS:]
        response.set_cookie(key=cls.COOKIE_NAME, value=".".join(tokens), **cls._attrs())

    @classmethod
    def consume(cls, response, request, nonce: str) -> None:
        tokens = [t for t in cls.tokens(request) if t != nonce]
        if tokens:
            response.set_cookie(key=cls.COOKIE_NAME, value=".".join(tokens), **cls._attrs())
        else:
            response.delete_cookie(cls.COOKIE_NAME, path="/")

    @classmethod
    def nonce_ok(cls, request, state_nonce: str) -> bool:
        if not state_nonce:
            return False
        return state_nonce in cls.tokens(request)

    @classmethod
    def peek(cls, state: str, provider: str = "") -> "dict | None":
        return cls.validate(state, provider, consume=False)

    @classmethod
    def consume_state(cls, state: str, provider: str = "") -> "dict | None":
        return cls.validate(state, provider, consume=True)

    @classmethod
    def validate(cls, state: str, provider: str = "", consume: bool = True) -> "dict | None":
        import json as _json
        import time as _time

        from src.domains.mgmt.user import db as user_db

        try:
            with user_db.db_lock:
                c = user_db._mg_db.cursor()
                c.execute(
                    "SELECT provider, data_json, expires FROM oauth_states WHERE state=?",
                    (state,),
                )
                row = c.fetchone()
            if not row:
                log.warning(f"validate_oauth_state: state={state[:20]}... NOT FOUND")
                return None
            db_provider = row[0]
            if provider and provider != db_provider:
                log.warning(
                    f"validate_oauth_state: provider mismatch (expected={provider}, db={db_provider})")
                return None
            if _time.time() > (row[2] or 0):
                log.warning(f"validate_oauth_state: state={state[:20]}... expired")
                return None
            if consume:
                with user_db.db_lock:
                    c = user_db._mg_db.cursor()
                    c.execute(
                        "DELETE FROM oauth_states WHERE state=? AND expires > ?",
                        (state, _time.time()),
                    )
                    consumed = c.rowcount
                    user_db._mg_db.commit()
                if consumed == 0:
                    log.warning(
                        f"validate_oauth_state: state={state[:20]}... already consumed or expired")
                    return None
            data = _json.loads(row[1] or "{}")
            data["_provider"] = db_provider
            return data
        except Exception as e:
            log.warning(f"validate_oauth_state failed: {e}")
            return None


class LoginThrottlePolicy:

    @staticmethod
    def locked_detail(throttle: dict) -> dict:
        detail = {"code": 429,
                  "error_code": throttle.get("error_code", ""),
                  "message": throttle.get("message", "")}
        if "email_configured" in throttle:
            detail["email_configured"] = throttle["email_configured"]
        if throttle.get("captcha"):
            detail["captcha"] = True
        return detail

    @classmethod
    def check_or_raise(cls, identifier: str, ip: str) -> None:
        from src.domains.mgmt.auth import login_throttle

        throttle = login_throttle.check_throttle(identifier, ip)
        if not throttle.get("allowed"):
            raise HTTPException(status_code=429, detail=cls.locked_detail(throttle))

    @classmethod
    def registration_key(cls, provider: str, ip: str) -> str:
        return f"reg:{provider or '-'}:{ip or '-'}"

    @classmethod
    def record_registration_failure(cls, provider: str, ip: str) -> None:
        cls.record_failure(cls.registration_key(provider, ip), ip)

    @staticmethod
    def record_failure(identifier: str, ip: str) -> None:
        from src.domains.mgmt.auth import login_throttle

        login_throttle.record_failure(identifier, ip)

    @staticmethod
    def clear(identifier: str, ip: str = "") -> None:
        from src.domains.mgmt.auth import login_throttle

        login_throttle.clear_failures(identifier, ip)

    @staticmethod
    def enforce_ip_rate_limit(ip: str) -> None:
        from src.domains.mgmt.auth import login_throttle

        if not login_throttle.check_oauth_rate_limit(
                ip, login_throttle.OAUTH_LOGIN_LIMIT, login_throttle.OAUTH_LOGIN_WINDOW):
            raise HTTPException(status_code=429,
                                detail={"code": 429, "message": "请求过于频繁，请稍后再试"})


class LoginMethodPolicy:

    LOGIN_STATUSES: tuple = (1, 4)

    @classmethod
    def alternative_login_exists(cls, grape_user_id: str) -> bool:
        from src.domains.mgmt.auth.grape_account_db import count_user_identities, has_password

        if has_password(grape_user_id):
            return True
        return count_user_identities(grape_user_id, statuses=cls.LOGIN_STATUSES) > 1

    @classmethod
    def would_lock_out(cls, grape_user_id: str) -> bool:
        return not cls.alternative_login_exists(grape_user_id)


class UnbindGuard:

    KEEP_ONE_MESSAGE = "至少保留一种登录方式，请先设置 Grape 密码"

    @staticmethod
    def remove(grape_user_id: str, provider: str, require_keep_one: bool = True) -> bool:
        from src.domains.mgmt.auth.grape_account_db import delete_external_identity

        return delete_external_identity(grape_user_id, provider,
                                        require_keep_one=require_keep_one)

    @staticmethod
    def keep_one_error(grape_user_id: str) -> HTTPException:
        return HTTPException(status_code=400, detail={
            "code": 400,
            "message": UnbindGuard.KEEP_ONE_MESSAGE,
            "need_set_password": True,
        })

    @classmethod
    def rejection(cls, grape_user_id: str) -> HTTPException:
        if LoginMethodPolicy.would_lock_out(grape_user_id):
            return cls.keep_one_error(grape_user_id)
        return HTTPException(status_code=404,
                             detail={"code": 404, "message": "未绑定该平台"})


class AccountDeactivationCascade:

    status_codes = {0: "ACCOUNT_DEACTIVATED", 2: "ACCOUNT_DELETED",
                    3: "ACCOUNT_DEACTIVATING"}
    messages = {0: "该账号已被停用，请联系管理员",
                2: "该账号已注销，无法登录",
                3: "该账号正在注销中，暂时无法登录"}

    @classmethod
    def soft_delete(cls, user_id: str) -> bool:
        from src.domains.mgmt.auth.grape_account_db import (
            increment_token_version,
            soft_delete_account,
        )

        ok = soft_delete_account(user_id)
        if not ok:
            return False
        try:
            increment_token_version(user_id)
        except Exception as e:
            log.warning(f"deactivation: increment_token_version failed for {user_id}: {e}")
        return True

    @classmethod
    def rollback_signup(cls, user_id: str) -> bool:
        from src.domains.mgmt.auth.grape_account_db import release_failed_signup_account

        return release_failed_signup_account(user_id)

    @classmethod
    def oauth_error_code(cls, status: int) -> str:
        if status == 0:
            return "account_disabled"
        if status == 3:
            return "account_deactivating"
        return "account_deleted"

    @classmethod
    def http_error(cls, status: int) -> HTTPException:
        status = int(status or 0)
        return HTTPException(status_code=403, detail={
            "code": 403,
            "error_code": cls.status_codes.get(status, "ACCOUNT_DEACTIVATED"),
            "message": cls.messages.get(status, "该账号已被停用，请联系管理员"),
        })


class ChannelGate:

    DISABLED_DETAIL = {"code": 403, "error_code": "CHANNEL_DISABLED",
                       "message": "该平台登录渠道已停用，请联系管理员"}

    @staticmethod
    def is_disabled(provider: str) -> bool:
        try:
            from src.domains.platform.public import is_table_backed

            if not is_table_backed():
                return False
            from sqlalchemy.orm import Session

            from src.kernel.persistence.engine import get_engine
            from src.kernel.persistence.repositories_platform_object import OAuthChannelRepo

            with Session(get_engine()) as s:
                row = OAuthChannelRepo.get(s, str(provider))
            if row is None:
                return False
            return not bool(getattr(row, "enabled", 1))
        except Exception as e:
            log.warning(f"channel-enabled recheck failed (fail-open): {e}")
            return False

    @classmethod
    def raise_if_disabled(cls, provider: str) -> None:
        if cls.is_disabled(provider):
            raise HTTPException(status_code=403, detail=dict(cls.DISABLED_DETAIL))
