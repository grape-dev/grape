from __future__ import annotations

import importlib
import os
import re
import sys
import traceback

DEFAULT_RUNTIME_MODULES = (
    "src.api.contracts_wiring",
    "src.domains.runtime.pipeline_status",
)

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
    argv0 = os.path.basename(sys.argv[0] or "?")
    return f"role={process_role() or '-'} pid={os.getpid()} process={argv0}"


def _bound_names() -> list[str]:
    try:
        from src.kernel.ports._base import bound_names

        return bound_names()
    except Exception:
        return []


def missing_ports(required=None) -> list[str]:
    bound = set(_bound_names())
    names = list(required if required is not None else DEFAULT_ASSEMBLY_PORTS)
    return [name for name in names if name not in bound]


def import_failures(modules=None) -> list[dict]:
    failures: list[dict] = []
    for dotted in (modules if modules is not None else DEFAULT_RUNTIME_MODULES):
        try:
            importlib.import_module(dotted)
        except Exception as exc:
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
    try:
        frames = traceback.extract_tb(exc.__traceback__)
    except Exception:
        return ""
    if not frames:
        return ""
    inside = [f for f in frames if f"{os.sep}src{os.sep}" in str(f.filename)]
    frame = (inside or frames)[-1]
    return f"{_relative_frame(frame.filename)}:{frame.lineno} in {frame.name}"


def extract_from_message(message: str) -> dict:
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
    message = str(exc or "")
    fields = extract_from_message(message)
    port = fields.get("port")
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
    try:
        from src.kernel.otel import resolve_ca_bundle

        info = resolve_ca_bundle()
        return {
            "path": info.get("path", ""),
            "source_var": info.get("source_var", ""),
            "exists": bool(info.get("exists")),
            "fallback": bool(info.get("fallback")),
        }
    except Exception:
        return {"path": "", "source_var": "", "exists": False, "fallback": False}


def check_assembly(*, role: str = "", required_ports=None,
                   required_modules=None) -> dict:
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
    _log = log
    if _log is None:
        try:
            from src.kernel.config import log as _log
        except Exception:
            import logging

            _log = logging.getLogger("devops-bot")
    if report.get("ok"):
        try:
            _log.info(format_report(report))
        except Exception:
            pass
        return True
    try:
        _log.error(format_report(report))
    except Exception:
        pass
    missing_modules = report.get("missing_modules") or []
    _fail = fail_fast if fail_fast is not None else fail_fast_requested()
    if missing_modules or _fail:
        raise SystemExit(
            "assembly selfcheck failed: " + format_report(report)
            + "；修复后重启进程（临时降级可设置 GRAPE_ASSEMBLY_FAIL_FAST=0，"
              "但关键模块导入缺失始终 fail-fast）")
    return False
