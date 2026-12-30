from __future__ import annotations

DEFAULT_BACKOFF_BASE_SECONDS = 60
DEFAULT_BACKOFF_CAP_SECONDS = 1800


def next_consecutive(prev_error_code: str, prev_consecutive, error_code: str) -> int:
    prev_code = str(prev_error_code or "")
    prev_n = int(prev_consecutive or 0)
    return (prev_n + 1) if prev_code == str(error_code or "") else 1


def compute_backoff_seconds(consecutive, base_seconds=DEFAULT_BACKOFF_BASE_SECONDS,
                            cap_seconds=DEFAULT_BACKOFF_CAP_SECONDS) -> int:
    n = int(consecutive or 0)
    if n <= 0:
        return 0
    base = max(int(base_seconds or DEFAULT_BACKOFF_BASE_SECONDS), 1)
    cap = max(int(cap_seconds or DEFAULT_BACKOFF_CAP_SECONDS), 1)
    return min(base * (2 ** (n - 1)), cap)

PLATFORM_ENVIRONMENT_FAILURE_CATEGORY = "platform_environment"

SERVER_URL_FAILURE_CODES = ("server_url_degraded", "server_url_missing")


def _iter_error_codes(errors) -> set:
    from src.domains.runtime.engine.sandbox_resource import parse_errors
    codes = set()
    for entry in parse_errors(errors):
        if isinstance(entry, dict):
            code = str(entry.get("error_code") or "").strip()
            if code:
                codes.add(code)
    return codes


def is_platform_environment_failure(*, error_code: str = "", errors=None) -> bool:
    """业务 API 基址（server_url_degraded/missing）类失败是否属平台/环境侧。

    派发侧无法为 worker 解析出可达业务 API 基址时，任务在执行前的 fail-closed 不是
    引擎自因失败，应与沙箱平台资源拒绝同口径从 worker 健康分中剥离。新行由失败入口
    写入 ``platform_environment`` 类别；历史行 ``failure_category`` 为空，读取时只从
    结构化 ``error_code`` / ``errors[].error_code`` 回溯识别，不扫描自由文本。
    """
    codes = {str(error_code or "").strip()} | _iter_error_codes(errors)
    return bool(codes & set(SERVER_URL_FAILURE_CODES))
