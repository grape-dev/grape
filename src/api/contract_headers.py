import re

HEADER_CONTRACT_VERSION = "X-Grape-Contract-Version"
HEADER_APP_ID = "x-grape-app"
HEADER_APP_VERSION = "x-grape-app-version"
LEGACY_APP_VERSION_HEADERS = ("x-grape-version", "app_version")

MAX_CONTRACT_VERSION_LEN = 64
MAX_APP_LEN = 32

_ALLOWED_RE = re.compile(r"^[A-Za-z0-9._+-]+$")


def _normalize(raw, max_len: int, lower: bool = False) -> str:
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value:
        return ""
    value = value[:max_len]
    if not _ALLOWED_RE.match(value):
        return ""
    return value.lower() if lower else value


def normalize_contract_version(raw) -> str:
    return _normalize(raw, MAX_CONTRACT_VERSION_LEN, lower=True)


def normalize_app_id(raw) -> str:
    return _normalize(raw, MAX_APP_LEN)


def normalize_app_version(raw) -> str:
    return _normalize(raw, MAX_APP_LEN)


def _header_value(headers, name: str) -> str:
    if headers is None:
        return ""
    try:
        value = headers.get(name)
        if value is not None:
            return value
    except Exception:
        pass
    target = name.lower()
    try:
        for key, value in headers.items():
            if str(key).lower() == target:
                return value
    except Exception:
        pass
    return ""


def parse_contract_headers(headers) -> dict:
    parsed = {"contract_version": "", "app_id": "", "app_version": ""}
    try:
        parsed["contract_version"] = normalize_contract_version(
            _header_value(headers, HEADER_CONTRACT_VERSION))
        parsed["app_id"] = normalize_app_id(_header_value(headers, HEADER_APP_ID))
        for name in (HEADER_APP_VERSION,) + LEGACY_APP_VERSION_HEADERS:
            value = normalize_app_version(_header_value(headers, name))
            if value:
                parsed["app_version"] = value
                break
    except Exception:
        pass
    return parsed


def current_contract_headers() -> dict:
    from src.kernel.config import (grape_app_id_var, grape_app_version_var,
                                   grape_contract_version_var)

    return {
        "contract_version": grape_contract_version_var.get(),
        "app_id": grape_app_id_var.get(),
        "app_version": grape_app_version_var.get(),
    }