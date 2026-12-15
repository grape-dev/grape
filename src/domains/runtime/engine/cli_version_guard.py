import shutil
import subprocess

from src.kernel.cli_version import (GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION,  # noqa: F401  供测试/调用方 monkeypatch
                             GRAPE_CLI_MIN_VERSION, format_version, intercept_floor,
                             parse_version, version_below)

__all__ = ["GRAPE_CLI_MIN_VERSION", "GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION",
           "parse_version", "version_below", "format_version", "intercept_floor",
           "issue_id_intercept_hint", "probe_cli_version", "check"]


def issue_id_intercept_hint(version, floor=None) -> str | None:
    if floor is None:
        floor = intercept_floor()
    if not floor:
        return None
    cur = parse_version(version)
    if not cur:
        return None
    if not version_below(cur, floor):
        return None
    _cur, _floor = format_version(cur), format_version(floor)
    return (
        f"grape CLI {_cur} 低于 {_floor}（不含 grape-cli #1634 的 issue_id 本地拦截）："
        f"非数字 --issue_id 不会被本地拦截，请求会打到 /api/issues//pending-review（历史症状为误导性 405）。"
        f"处理：把 worker 侧 grape CLI 升级到 >= {_floor}（重跑 install-worker.sh）；"
        f"调用前先用 `grape issues detail --json-out` 取返回体里的 issue_id 字段"
        f"（内部 id，不是 GitCode issue number）。")


def probe_cli_version(binary: str = "", timeout: float = 5.0) -> str:
    exe = binary or shutil.which("grape") or ""
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=timeout)
    except Exception:
        return ""
    lines = [ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def check(log=None, version: str | None = None, probe=None) -> dict:
    say = log or (lambda msg: None)
    if version is None:
        try:
            version = (probe or probe_cli_version)()
        except Exception as e:
            say(f"grape CLI 版本核对跳过（探活失败：{e}）")
            return {"status": "unknown", "version": "", "floor": "", "detail": str(e)}
    floor = intercept_floor()
    hint = issue_id_intercept_hint(version, floor=floor)
    if hint:
        say(hint)
        return {"status": "stale", "version": format_version(parse_version(version)),
                "floor": format_version(floor), "detail": hint}
    return {"status": "ok" if parse_version(version) else "unknown",
            "version": str(version or ""), "floor": format_version(floor) if floor else ""}
