#!/usr/bin/env python3
import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src.domains.runtime.engine import cli_env_guard as guard

WRAPPER_MARK = "grape-env-wrapper (Issue #4479)"


def _read_shebang(path: str) -> str:
    try:
        with open(path, "rb") as f:
            first = f.readline(512)
        line = first.decode("utf-8", "replace").strip()
    except OSError:
        return ""
    return line[2:].strip() if line.startswith("#!") else ""


def _is_wrapper(path: str) -> bool:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return WRAPPER_MARK in f.read(4096)
    except OSError:
        return False


def diagnose(probe: bool = False) -> dict:
    grape = shutil.which("grape") or ""
    reasons = guard.mismatch_reasons(os.environ)
    probe_info = None
    entry_reasons = []
    if grape:
        if probe:
            ok, detail = guard.probe_cli(grape)
            probe_info = {"ok": ok, "detail": detail}
            entry_reasons = guard.entry_mismatch_reasons(
                grape, probe_result=(ok, detail))
        else:
            entry_reasons = guard.entry_mismatch_reasons(grape)
    info = {
        "grape": grape,
        "python": sys.executable,
        "python_prefix": sys.prefix,
        "python_base_prefix": getattr(sys, "base_prefix", sys.prefix),
        "python_version": "%d.%d.%d" % sys.version_info[:3],
        "PYTHONHOME": os.environ.get("PYTHONHOME", ""),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
        "reasons": reasons,
        "entry_reasons": entry_reasons,
        "wrapper": bool(grape) and _is_wrapper(grape),
        "status": "degraded" if (reasons or entry_reasons) else "ok",
        "hint": (guard.repair_hint(reasons) if reasons
                 else (guard.entry_repair_hint(entry_reasons) if entry_reasons else "")),
    }
    if probe_info is not None:
        info["probe"] = probe_info
        ok, detail = probe_info["ok"], probe_info["detail"]
        if not ok and any(m in detail for m in guard.MISMATCH_MARKERS):
            info["status"] = "degraded"
            if not info["hint"]:
                info["hint"] = guard.repair_hint([])
        elif not ok and any(m in detail for m in guard.CLI_MODULE_MISMATCH_MARKERS):
            info["status"] = "degraded"
            if not info["hint"]:
                info["hint"] = guard.entry_repair_hint([detail])
        elif not ok:
            info["status"] = "unknown"
    return info


def apply_fix(grape: str) -> dict:
    if not grape:
        return {"fixed": False, "detail": "grape not found on PATH"}
    path = os.path.realpath(grape)
    if _is_wrapper(path):
        return {"fixed": True, "detail": f"wrapper already present: {path}"}
    shebang = _read_shebang(path)
    python = shebang.split()[0] if shebang else ""
    if not python or not os.path.exists(python) or "python" not in os.path.basename(python):
        return {"fixed": False, "detail": f"cannot derive venv interpreter from shebang: {shebang!r}"}
    real = path + "-real"
    try:
        if os.path.exists(real):
            os.remove(real)
        os.rename(path, real)
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n"
                    f"# {WRAPPER_MARK}\n"
                    "# 执行前剥离 PYTHONHOME/PYTHONPATH：否则 venv 解释器会按外部 PYTHONHOME\n"
                    "# 加载异版本标准库 re/_sre，启动即 AssertionError: SRE module mismatch。\n"
                    "unset PYTHONHOME PYTHONPATH\n"
                    f'exec "{python}" "{real}" "$@"\n')
        os.chmod(path, 0o755)
    except OSError as e:
        if not os.path.exists(path) and os.path.exists(real):
            os.rename(real, path)
        return {"fixed": False, "detail": f"failed: {e}"}
    return {"fixed": True, "detail": f"wrapper installed: {path} -> {real}"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="grape CLI 解释器环境自检（Issue #4479）")
    ap.add_argument("--probe", action="store_true", help="额外实测 grape --version")
    ap.add_argument("--fix", action="store_true", help="给当前 venv 的 grape 补/重建包装入口")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    info = diagnose(probe=args.probe)
    if args.fix:
        fix = apply_fix(info["grape"])
        if fix.get("fixed"):
            info = diagnose(probe=True)
        info["fix"] = fix
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(f"grape      : {info['grape'] or '(未安装)'}")
        print(f"python     : {info['python']} ({info['python_version']})")
        print(f"prefix     : {info['python_prefix']} (base={info['python_base_prefix']})")
        print(f"PYTHONHOME : {info['PYTHONHOME'] or '(未设置)'}")
        print(f"PYTHONPATH : {info['PYTHONPATH'] or '(未设置)'}")
        print(f"包装入口   : {'是' if info['wrapper'] else '否'}")
        print(f"状态       : {info['status']}")
        if info.get("probe"):
            print(f"实测       : ok={info['probe']['ok']} {info['probe']['detail']}")
        if info.get("hint"):
            print(f"修复       : {info['hint']}")
        if info.get("fix") and not info["fix"].get("fixed"):
            print(f"自修复     : 失败（{info['fix']['detail']}）")
    return 0 if info["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())