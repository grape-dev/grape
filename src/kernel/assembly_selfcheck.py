"""进程装配能力自检与异常归因（Issue #4887）。

背景：A2A 派发/事件路由在**没有装配层**（``src/api/contracts_wiring.py`` 未加载）
或运行进程缺少模块（如 ``src.api.pipeline_status``）时，只在请求期抛
``PortNotBound`` / ``ModuleNotFoundError``，并被压成通用 ``Unexpected server error``，
没有端口名/模块名/堆栈，无法归因。

本模块提供两件事，全部只依赖 kernel（不得 import domains）：

1. ``check_assembly``：按进程角色校验「端口已绑定 + 关键模块可在**本进程**导入」。
   启动期调用（``server_common.init_process_db``）与 A2A 入口派发前调用同一口径。
2. ``attribution_for_exception`` / ``extract_from_message``：把异常或已知错误文案
   归一为可归因字段（模块名 / 端口名 / 堆栈首帧），供 ``failure_info`` 复用。
"""
from __future__ import annotations

import importlib
import os
import re
import sys
import traceback

# 运行进程必须能在**本进程** import 的关键模块（仓库里有文件 ≠ 运行进程能 import）。
DEFAULT_RUNTIME_MODULES = (
    "src.api.contracts_wiring",
    "src.api.pipeline_status",
)

# 装配层负责绑定的关键 kernel 端口；缺失即「本进程没有装配能力」。
DEFAULT_ASSEMBLY_PORTS = (
    "vcs_cards",
    "vcs_provider",
    "pipeline",
)

FAIL_FAST_ENV = "GRAPE_ASSEMBLY_FAIL_FAST"
_TRUTHY = {"1", "true", "yes", "on", "strict"}

_PORT_RE = re.compile(r"kernel port ['\"]([^'\"]+)['\"] is not bound")
_MODULE_RE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")


def process_role() -> str:
    return (os.environ.get("GRAPE_PROCESS_ROLE") or "").strip().lower()


def process_label() -> str:
    """进程身份标签（角色 / pid / 入口），用于日志与失败详情。"""
    argv0 = os.path.basename(sys.argv[0] or "?")
    return f"role={process_role() or '-'} pid={os.getpid()} process={argv0}"


def _bound_names() -> list[str]:
    try:
        from src.kernel.ports._base import bound_names

        return bound_names()
    except Exception:  # noqa: BLE001 - 自检自身不得因端口模块异常而崩
        return []


def missing_ports(required=None) -> list[str]:
    """返回 required 中尚未绑定的端口名（稳定排序）。"""
    bound = set(_bound_names())
    names = list(required if required is not None else DEFAULT_ASSEMBLY_PORTS)
    return [name for name in names if name not in bound]


def import_failures(modules=None) -> list[dict]:
    """在**当前进程**逐个 import，返回失败记录（module/error_type/message）。"""
    failures: list[dict] = []
    for dotted in (modules if modules is not None else DEFAULT_RUNTIME_MODULES):
        try:
            importlib.import_module(dotted)
        except Exception as exc:  # noqa: BLE001 - 收齐全部失败项再统一上报
            failures.append({
                "module": dotted,
                "error_type": type(exc).__name__,
                "message": str(exc)[:300],
            })
    return failures


def _relative_frame(filename: str) -> str:
    text = str(filename or "")
    marker = f"{os.sep}src{os.sep}"
    idx = text.rfind(marker)
    if idx >= 0:
        return "src/" + text[idx + len(marker):].lstrip(os.sep)
    return text


def first_project_frame(exc: BaseException) -> str:
    """异常栈中最后一个项目内帧（``src/...:lineno in func``）。

    取最后一个（最深）帧而不是首帧，定位的是真正抛错点；无 ``src/`` 帧时退回
    最深帧，保证任何异常都有可读位置。
    """
    try:
        frames = traceback.extract_tb(exc.__traceback__)
    except Exception:  # noqa: BLE001
        return ""
    if not frames:
        return ""
    inside = [f for f in frames if f"{os.sep}src{os.sep}" in str(f.filename)]
    frame = (inside or frames)[-1]
    return f"{_relative_frame(frame.filename)}:{frame.lineno} in {frame.name}"


def extract_from_message(message: str) -> dict:
    """从错误文案中提取端口名 / 模块名（PortNotBound、ModuleNotFoundError 形态）。"""
    text = str(message or "")
    out: dict = {}
    match = _PORT_RE.search(text)
    if match:
        out["port"] = match.group(1)
    match = _MODULE_RE.search(text)
    if match:
        out["module"] = match.group(1)
    return out


def attribution_for_exception(exc: BaseException) -> dict:
    """把异常归一为可归因字段：error_type / message / module / port / first_frame。"""
    message = str(exc or "")
    fields = extract_from_message(message)
    port = fields.get("port")
    # 仅 PortNotBound 自带 .name（端口名，比文案解析更可靠）。ModuleNotFoundError/
    # ImportError/NameError 也带 .name（是模块/变量名），不能当 port 兜底，否则
    # 模块缺失被同时写成 port，违背「端口与模块可区分、未知不填」。
    if not port:
        from src.kernel.ports._base import PortNotBound

        if isinstance(exc, PortNotBound):
            port = str(getattr(exc, "name", "") or "") or ""
    frame = first_project_frame(exc)
    module = fields.get("module") or ""
    if not module and frame:
        module = frame.split(":", 1)[0]
    info = {
        "error_type": type(exc).__name__,
        "message": message,
        "first_frame": frame,
    }
    if module:
        info["module"] = module
    if port:
        info["port"] = port
    return info


def _ca_bundle_diagnostic() -> dict:
    """relay TLS CA 解析结果（Issue #7523）：只记录，不参与 ``ok``/``enforce``。"""
    try:
        from src.kernel.otel import resolve_ca_bundle

        info = resolve_ca_bundle()
        return {
            "path": info.get("path", ""),
            "source_var": info.get("source_var", ""),
            "exists": bool(info.get("exists")),
            "fallback": bool(info.get("fallback")),
        }
    except Exception:  # noqa: BLE001 - 诊断字段不得让自检崩溃
        return {"path": "", "source_var": "", "exists": False, "fallback": False}


def check_assembly(*, role: str = "", required_ports=None,
                   required_modules=None) -> dict:
    """按角色校验端口绑定与关键模块导入，返回结构化报告。"""
    _role = (role or process_role() or "unknown")
    _ports = list(required_ports if required_ports is not None else DEFAULT_ASSEMBLY_PORTS)
    _mods = list(required_modules if required_modules is not None
                 else DEFAULT_RUNTIME_MODULES)
    missing = missing_ports(_ports)
    module_failures = import_failures(_mods)
    ok = not missing and not module_failures
    hint_parts: list[str] = []
    if missing:
        hint_parts.append(
            "端口未绑定：" + ", ".join(missing)
            + "；确认本进程启动期调用了 src/api/contracts_wiring.py::bind_all()")
    if module_failures:
        hint_parts.append(
            "关键模块无法导入：" + ", ".join(f["module"] for f in module_failures)
            + "；确认部署包/worker MANIFEST 已包含该模块（仓库有文件≠运行进程可 import）")
    return {
        "ok": ok,
        "role": _role,
        "process": process_label(),
        "bound_ports": _bound_names(),
        "required_ports": _ports,
        "missing_ports": missing,
        "required_modules": _mods,
        "missing_modules": module_failures,
        # 只记录诊断：不改 ok、不改 enforce()，缺失证书不得 fail-fast（Issue #7523）。
        "ca_bundle": _ca_bundle_diagnostic(),
        "hint": "；".join(hint_parts),
    }


def format_report(report: dict) -> str:
    if not report:
        return "assembly selfcheck: empty report"
    head = f"assembly selfcheck role={report.get('role')} ok={report.get('ok')}"
    details: list[str] = []
    if report.get("missing_ports"):
        details.append("missing_ports=" + ",".join(report["missing_ports"]))
    if report.get("missing_modules"):
        details.append("missing_modules=" + ",".join(
            f"{m.get('module')}({m.get('error_type')}: {m.get('message')})"
            for m in report["missing_modules"]))
    return head + (" " + " ".join(details) if details else "")


def fail_fast_requested() -> bool:
    return (os.environ.get(FAIL_FAST_ENV) or "").strip().lower() in _TRUTHY


def enforce(report: dict, *, log=None, fail_fast: bool | None = None) -> bool:
    """上报自检报告：模块导入缺失恒 fail-fast，端口缺失按显式开关决定是否退出。

    返回值：``True`` 表示自检通过；``False`` 表示缺失但被降级放行。缺失关键
    模块（正是 #4887 的 ``No module named`` 故障形态）直接 ``SystemExit``，避免
    运行期才以通用 500 暴露。
    """
    _log = log
    if _log is None:
        try:
            from src.kernel.config import log as _log
        except Exception:  # noqa: BLE001
            import logging

            _log = logging.getLogger("devops-bot")
    if report.get("ok"):
        try:
            _log.info(format_report(report))
        except Exception:  # noqa: BLE001
            pass
        return True
    try:
        _log.error(format_report(report))
    except Exception:  # noqa: BLE001
        pass
    missing_modules = report.get("missing_modules") or []
    _fail = fail_fast if fail_fast is not None else fail_fast_requested()
    if missing_modules or _fail:
        raise SystemExit(
            "assembly selfcheck failed: " + format_report(report)
            + "；修复后重启进程（临时降级可设置 GRAPE_ASSEMBLY_FAIL_FAST=0，"
              "但关键模块导入缺失始终 fail-fast）")
    return False