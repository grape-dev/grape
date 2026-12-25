"""启动期可观测装配自检（Issue #7244）。

「5xx 必落一条应用侧 ERROR」依赖两个装配点：request-log middleware（落 access-log
与 request_id）与全局异常处理器（落 ``API error`` 诊断字段）。两者由不同入口安装，
任一漏装都会让 5xx 静默——事故表现就是 nginx 有 500、应用侧零记录。这里把安装结果
登记在 app.state，供启动日志与 ``/healthz`` 暴露，使漏装可被巡检发现。

登记是幂等的：重复装配同一 app 只保留首次结果，不会因入口二次调用而误报。
"""
from __future__ import annotations

REQUEST_LOG_ATTR = "_grape_request_log_installed"
EXCEPTION_HANDLERS_ATTR = "_grape_exception_handlers_installed"


def mark_request_log_installed(app) -> None:
    """登记 request-log middleware 已装配（由 request-log 安装点调用）。"""
    setattr(app.state, REQUEST_LOG_ATTR, True)


def observability_install_flags(app) -> dict:
    """当前进程的可观测装配布尔位（供启动日志与 readiness 暴露）。"""
    return {
        "request_log_middleware": bool(getattr(app.state, REQUEST_LOG_ATTR, False)),
        "exception_handlers": bool(getattr(app.state, EXCEPTION_HANDLERS_ATTR, False)),
    }


def install_checks(app) -> dict:
    """把布尔位转成 readiness 可读的状态（ok / missing:<name>）。"""
    flags = observability_install_flags(app)
    missing = [name for name, ok in flags.items() if not ok]
    return {
        "observability_install": "ok" if not missing else "missing: " + ",".join(missing),
        "request_log_middleware": "ok" if flags["request_log_middleware"] else "missing",
        "exception_handlers": "ok" if flags["exception_handlers"] else "missing",
    }


def readiness_install_fields(app, checks: dict, status: str) -> tuple[str, dict]:
    """把可观测装配自检并入 readiness：更新 checks/status，返回响应字段。"""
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
    """启动日志显式声明装配结果，并返回同一份布尔位。"""
    from src.kernel.config import log

    flags = observability_install_flags(app)
    suffix = f" ({service_name})" if service_name else ""
    log.info(
        "observability install selfcheck%s: request_log_middleware=%s exception_handlers=%s",
        suffix, flags["request_log_middleware"], flags["exception_handlers"],
    )
    return flags
