
import os

from fastapi import Response

COOKIE_NAME = "refresh_token"
COOKIE_PATH = "/api/auth"
COOKIE_MAX_AGE = 7 * 24 * 3600


def _cookie_secure() -> bool:
    return os.environ.get("COOKIE_SECURE", "false").lower() in ("true", "1", "yes")


def set_refresh_cookie(response: Response, refresh_token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        secure=_cookie_secure(),
        samesite="strict",
        path=COOKIE_PATH,
        max_age=COOKIE_MAX_AGE,
    )


def clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        key=COOKIE_NAME,
        path=COOKIE_PATH,
        secure=_cookie_secure(),
        samesite="strict",
    )


def get_refresh_token(request) -> str:
    return request.cookies.get(COOKIE_NAME, "")


def app_base() -> str:
    return (os.environ.get("APP_BASE_PATH", "") or "").rstrip("/")
