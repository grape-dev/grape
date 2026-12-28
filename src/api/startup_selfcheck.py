from __future__ import annotations

REQUEST_LOG_ATTR = "_grape_request_log_installed"
EXCEPTION_HANDLERS_ATTR = "_grape_exception_handlers_installed"


def mark_request_log_installed(app) -> None:
    setattr(app.state, REQUEST_LOG_ATTR, True)


def observability_install_flags(app) -> dict:
    return {
        "request_log_middleware": bool(getattr(app.state, REQUEST_LOG_ATTR, False)),
        "exception_handlers": bool(getattr(app.state, EXCEPTION_HANDLERS_ATTR, False)),
    }


def install_checks(app) -> dict:
    flags = observability_install_flags(app)
    missing = [name for name, ok in flags.items() if not ok]
    return {
        "observability_install": "ok" if not missing else "missing: " + ",".join(missing),
        "request_log_middleware": "ok" if flags["request_log_middleware"] else "missing",
        "exception_handlers": "ok" if flags["exception_handlers"] else "missing",
    }


def git_proxy_readiness_check(checks: dict, status: str) -> str:
    from src.api.d109_startup import git_proxy_configured

    if git_proxy_configured():
        checks["git_proxy_configured"] = "ok"
        return status
    checks["git_proxy_configured"] = "missing: GRAPE_GIT_PROXY_BASE"
    if status == "ok":
        return "degraded"
    return status


def readiness_install_fields(app, checks: dict, status: str) -> tuple[str, dict]:
    info = install_checks(app)
    checks["observability_install"] = info["observability_install"]
    if info["observability_install"] != "ok" and status == "ok":
        status = "degraded"
    payload = {
        "request_log_middleware": info["request_log_middleware"] == "ok",
        "exception_handlers": info["exception_handlers"] == "ok",
    }
    return status, payload


def log_install_state(app, service_name: str = "") -> dict:
    from src.kernel.config import log

    flags = observability_install_flags(app)
    suffix = f" ({service_name})" if service_name else ""
    log.info(
        "observability install selfcheck%s: request_log_middleware=%s exception_handlers=%s",
        suffix, flags["request_log_middleware"], flags["exception_handlers"],
    )
    return flags
