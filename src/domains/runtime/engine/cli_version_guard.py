import shutil
import subprocess

from src.domains.runtime.engine.cli_env_guard import (CLI_MODULE_MISMATCH_MARKERS,
                                                       cli_probe_timeout,
                                                       entry_repair_hint)
from src.kernel.cli_version import (GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION,
                             GRAPE_CLI_MIN_VERSION, MIN_PYTHON, format_version,
                             intercept_floor, parse_version, version_below)

__all__ = ["GRAPE_CLI_MIN_VERSION", "GRAPE_CLI_ISSUE_ID_INTERCEPT_VERSION", "MIN_PYTHON",
           "parse_version", "version_below", "format_version", "intercept_floor",
           "issue_id_intercept_hint", "deployment_gate_hint", "python_floor_hint",
           "probe_cli_version", "probe_cli_version_detail", "check"]

WARN_TOOLCHAIN = "WARN toolchain:"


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


def deployment_gate_hint(version, floor=None) -> str | None:
    if floor is None:
        floor = GRAPE_CLI_MIN_VERSION
    if not floor:
        return None
    cur = parse_version(version)
    if not cur or not version_below(cur, floor):
        return None
    _cur, _floor = format_version(cur), format_version(floor)
    return (
        f"grape CLI {_cur} 低于部署门 {_floor}（不含 GRAPE_AUTH_FILE 兜底读取）："
        f"worker 任务环境只注入 GRAPE_AUTH_FILE 时每条命令都会 Missing token。"
        f"处理：把 worker 侧 grape CLI 升级到 >= {_floor}"
        f"（重跑 install-worker.sh，或 pip install --upgrade git+https://gitcode.com/grape-dev/grape-cli.git）；"
        f"升级前兜底：先执行 export GRAPE_SESSION_TOKEN=$(cat \"$GRAPE_AUTH_FILE\") 再调用 grape 命令。")


def python_floor_hint(python_version) -> str | None:
    """python 解释器低于 `MIN_PYTHON` → 可 grep 的固定关键字告警；未知/达标 → None。"""
    cur = parse_version(python_version)
    if not cur or not version_below(cur, MIN_PYTHON):
        return None
    return (
        f"{WARN_TOOLCHAIN} python3 {format_version(cur)} 低于 {format_version(MIN_PYTHON)}；"
        f"任务会话的随包依赖轮子按 {format_version(MIN_PYTHON)} 构建（cp312），低版本装不上。"
        f"处理：重跑 install-worker.sh 以供给 bundled 解释器。"
    )


def probe_cli_version_detail(binary: str = "", timeout: float = 0.0) -> dict:
    exe = binary or shutil.which("grape") or ""
    if not exe:
        return {"version": "", "detail": "grape not found", "module_mismatch": False}
    _timeout = timeout if timeout > 0 else cli_probe_timeout()
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=_timeout)
    except Exception as e:
        return {"version": "", "detail": f"{type(e).__name__}: {e}", "module_mismatch": False}
    text = f"{out.stdout or ''}\n{out.stderr or ''}".strip()
    mismatch = any(marker in text for marker in CLI_MODULE_MISMATCH_MARKERS)
    lines = [ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()]
    version = lines[-1] if lines else ""
    if mismatch or out.returncode != 0:
        version = ""
    return {"version": version, "detail": text or f"exit={out.returncode}",
            "module_mismatch": mismatch}


def probe_cli_version(binary: str = "", timeout: float = 0.0) -> str:
    return probe_cli_version_detail(binary, timeout=timeout).get("version") or ""


def check(log=None, version: str | None = None, probe=None, python_version: str | None = None) -> dict:
    """启动期工具链核对（warn-only，不阻断、不改变现有返回值语义）。

    `python_version` 缺省（None）= 未知，不判定、不告警；调用方传入运行解释器版本时才核对下限，
    避免「未知 ≠ 陈旧」误报。

    `status` 区分三种漂移，因为处置不同（CLI 要重装随包轮子，python 要换解释器）：
    `stale` = grape CLI 低于功能门/部署门（`detail` 给升级提示）；`degraded` = 入口与
    `grape_cli` 模块失配（`detail` 给检测告警提示）；`python-stale` = 仅 python
    低于基线（`detail` 给解释器提示）；`ok` / `unknown` = 达标 / 无法解析。两者同时漂移时
    `status=stale`、`detail` 为 CLI 侧原因，`python_detail` 始终承载 python 侧原因。
    `deployment_stale` / `feature_stale` 分别承载部署门与功能门的陈旧判定。
    """
    say = log or (lambda msg: None)
    py_hint = python_floor_hint(python_version) if python_version is not None else None
    if py_hint:
        say(py_hint)
    python_stale = bool(py_hint)
    detail = ""
    if version is None:
        if probe is not None:
            try:
                version = probe()
            except Exception as e:
                say(f"grape CLI 版本核对跳过（探活失败：{e}）")
                return {"status": "unknown", "version": "", "floor": "", "detail": str(e),
                        "python_stale": python_stale, "python_detail": py_hint or "",
                        "deployment_stale": False, "feature_stale": False}
        else:
            probe_result = probe_cli_version_detail()
            version = probe_result.get("version") or ""
            detail = probe_result.get("detail") or ""
            if probe_result.get("module_mismatch"):
                floor = intercept_floor()
                hint = entry_repair_hint([detail] if detail else [])
                say(hint)
                return {"status": "degraded", "version": "",
                        "floor": format_version(floor) if floor else "",
                        "detail": hint,
                        "python_stale": python_stale, "python_detail": py_hint or "",
                        "deployment_stale": False, "feature_stale": False}
    floor = intercept_floor()
    deploy_hint = deployment_gate_hint(version) if floor is not None else None
    hint = issue_id_intercept_hint(version, floor=floor)
    hints = [h for h in (deploy_hint, hint) if h]
    for h in hints:
        say(h)
    if hints:
        status = "stale"
    else:
        status = "ok" if parse_version(version) else "unknown"
    if python_stale and status == "ok":
        status = "python-stale"
    detail = "\n".join(hints) if hints else ((py_hint or "") if status == "python-stale" else detail)
    return {"status": status, "version": str(version or ""),
            "floor": format_version(floor) if floor else "",
            "detail": detail,
            "python_stale": python_stale, "python_detail": py_hint or "",
            "deployment_stale": bool(deploy_hint), "feature_stale": bool(hint)}
