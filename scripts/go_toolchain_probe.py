#!/usr/bin/env python3
"""worker 启动期 Go 工具链与 go.mod 声明对齐探测（只告警，不阻断）。

扫描任务工作区下已检出的 go.mod，对比其 `go` 指令与 PATH 上实际 `go version`，
差异只输出「期望 / 实际 / 处置建议」。任务工作区根目录本身没有 go.mod 时，
发现下层仓库的 go.mod，使启动期探测对已检出的任务仓库生效。

始终 exit 0：它不能成为启动门禁。阻断属于 scripts/deploy_preflight.py
（其 exit 1 = 不得启动），两者不得合并。

用法：
    python3 scripts/go_toolchain_probe.py --dir <任务工作区根目录>
    python3 scripts/go_toolchain_probe.py --dir <任务工作区根目录> --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

_GO_DIRECTIVE_RE = re.compile(r"^\s*go\s+([0-9]+(?:\.[0-9]+){1,2})\s*(?://.*)?$", re.MULTILINE)
_GO_VERSION_RE = re.compile(r"go version go([0-9]+(?:\.[0-9]+)+)")
_SKIP_DIRS = frozenset({".git", "node_modules", "vendor", ".venv", "__pycache__", ".tmp", "dist", "build", "target"})
_MAX_GO_MODS = 200


def parse_go_directive(text: str) -> str | None:
    """取 go.mod 的 `go` 指令版本；无指令返回 None。"""
    match = _GO_DIRECTIVE_RE.search(text)
    return match.group(1) if match else None


def parse_go_version(output: str) -> str | None:
    """取 `go version` 输出里的实际版本；无法解析返回 None。"""
    match = _GO_VERSION_RE.search(output)
    return match.group(1) if match else None


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def version_at_least(required: str, actual: str) -> bool:
    """实际版本是否不低于声明版本；对齐 1.21 与 1.21.0 这类不同段数。"""
    req, act = _version_tuple(required), _version_tuple(actual)
    width = max(len(req), len(act))
    return act + (0,) * (width - len(act)) >= req + (0,) * (width - len(req))


def discover_go_modules(root: str, max_depth: int | None = None, limit: int = _MAX_GO_MODS) -> list[str]:
    """定位 root 自身或下层目录中的 go.mod；不进入嵌套 go module，max_depth 非空时限制层数。"""
    root_abs = os.path.abspath(root)
    if os.path.isfile(os.path.join(root_abs, "go.mod")):
        return [root_abs]
    if not os.path.isdir(root_abs):
        return []
    found: list[str] = []
    for current, dirs, files in os.walk(root_abs):
        depth = current[len(root_abs):].count(os.sep)
        if max_depth is not None and depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = [
                name for name in dirs
                if name not in _SKIP_DIRS and not name.startswith(".grape-bootstrap")
            ]
        if "go.mod" in files:
            found.append(current)
            dirs[:] = []
            if len(found) >= limit:
                break
    return found


def _read_go_directive(directory: str) -> str | None:
    path = os.path.join(directory, "go.mod")
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return parse_go_directive(handle.read())
    except OSError:
        return None


def _actual_version(go_bin: str) -> tuple[str | None, str | None]:
    """返回 (实际版本, 失败原因)。"""
    try:
        result = subprocess.run(
            [go_bin, "version"], capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, (result.stderr or "").strip() or f"exit {result.returncode}"
    return parse_go_version(result.stdout), None


def _build_report(directory: str, go_bin: str, actual: str | None, failure: str | None, resolved: str) -> dict:
    required = _read_go_directive(directory)
    report = {
        "dir": directory,
        "go_bin": go_bin,
        "go_path": resolved,
        "required": required,
        "actual": actual,
        "ok": None,
        "error": failure,
    }
    if actual is None:
        report["ok"] = False
        return report
    if required is None:
        report["ok"] = None
        return report
    report["ok"] = version_at_least(required, actual)
    return report


def probe(directory: str, go_bin: str) -> dict:
    actual, failure = _actual_version(go_bin)
    resolved = shutil.which(go_bin) or go_bin
    return _build_report(directory, go_bin, actual, failure, resolved)


def format_report(report: dict) -> str:
    actual = report["actual"]
    resolved = report["go_path"]
    required = report["required"]
    if actual is None:
        return (
            f"[go-probe] ⚠️ 无法执行 go（{report['go_bin']}）：{report['error']}\n"
            "  处置建议: 确认镜像装配了 Go 工具链且 PATH 中 /usr/local/go/bin 在 /usr/bin 之前。"
        )
    head = f"[go-probe] go={actual} path={resolved} dir={report['dir']}"
    if required is None:
        return head + "\n  未找到 go.mod 的 go 指令，无需比对。"
    if report["ok"]:
        return head + f"\n  满足 go.mod 声明 go >= {required}。"
    return (
        f"[go-probe] ⚠️ Go 工具链版本低于 go.mod 声明（只告警，不阻断）\n"
        f"  期望: go >= {required}（{os.path.join(report['dir'], 'go.mod')}）\n"
        f"  实际: go {actual}（{resolved}）\n"
        "  处置建议: 确认 PATH 中 /usr/local/go/bin 在 /usr/bin 之前；否则升级镜像 GO_VERSION。"
    )


def collect_reports(root: str, go_bin: str) -> list[dict]:
    targets = discover_go_modules(root)
    actual, failure = _actual_version(go_bin)
    resolved = shutil.which(go_bin) or go_bin
    if not targets:
        return [_build_report(os.path.abspath(root), go_bin, actual, failure, resolved)]
    return [_build_report(target, go_bin, actual, failure, resolved) for target in targets]


def default_probe_root() -> str:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from src.kernel.workspace_paths import resolve_task_root
    return resolve_task_root()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Go toolchain vs go.mod probe (warn-only)")
    parser.add_argument("--dir", default="", help="包含 go.mod 或任务仓库的工作区目录（默认按统一任务根解析）")
    parser.add_argument("--go-bin", default="go", help="go 可执行文件（默认 PATH 上的 go）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)

    try:
        reports = collect_reports(args.dir or default_probe_root(), args.go_bin)
        if args.json:
            payload = reports[0] if len(reports) == 1 else reports
            print(json.dumps(payload, ensure_ascii=False))
        else:
            for report in reports:
                print(format_report(report))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        print(f"[go-probe] ⚠️ 探测失败（忽略，不阻断启动）：{exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())