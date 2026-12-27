#!/usr/bin/env python3
"""Release gate for the jq capability contract (Issue #7934)."""
from __future__ import annotations

import pathlib
import re
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.kernel import worker_package
from src.domains.runtime.engine import jq_guard

PREFIX = "[jq-contract]"


def _pin_version(text: str) -> str:
    m = re.search(r"ARG\s+JQ_VERSION=([0-9][0-9.]*)", text)
    return m.group(1) if m else ""


def check_dockerfile(path: pathlib.Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    rel = str(path.relative_to(ROOT))
    errors: list[str] = []
    version = _pin_version(text)
    if not version:
        errors.append(f"{rel}: missing ARG JQ_VERSION pin")
    elif version != worker_package.JQ_VERSION:
        errors.append(
            f"{rel}: JQ_VERSION={version} differs from worker_package.JQ_VERSION="
            f"{worker_package.JQ_VERSION}")
    for arch in ("amd64", "arm64"):
        if not re.search(rf"ARG\s+JQ_SHA256_{arch.upper()}=[0-9a-f]{{64}}", text):
            errors.append(f"{rel}: missing sha256 pin for {arch}")
    if "jq-linux-${_arch}" not in text and "jq-linux-" not in text:
        errors.append(f"{rel}: does not download pinned jq release binary")
    if "src/domains/runtime/engine/jq_guard.py" not in text:
        errors.append(f"{rel}: does not copy jq_guard.py for build-time validation")
    if "--contract" not in text:
        errors.append(f"{rel}: build-time validation does not run jq_guard --contract")
    if ".local/bin/jq" not in text:
        errors.append(f"{rel}: does not clear $HOME/.local/bin/jq shim")
    return errors


def check_installer() -> list[str]:
    text = (ROOT / "scripts" / "install-worker.sh").read_text(encoding="utf-8")
    errors: list[str] = []
    if "contract_probe" not in text:
        errors.append("scripts/install-worker.sh: installer does not use contract_probe")
    if ".local/bin/jq" not in text:
        errors.append("scripts/install-worker.sh: installer does not handle .local/bin/jq shim")
    if "--slurpfile" not in text or "--argjson" not in text:
        errors.append("scripts/install-worker.sh: inline fallback lacks slurpfile/argjson checks")
    return errors


def check_runtime_jq() -> tuple[list[str], str]:
    exe = shutil.which("jq")
    if not exe:
        return [], "SKIP: jq not found in PATH"
    result = jq_guard.contract_probe()
    if result.get("status") != jq_guard.STATUS_OK:
        return [f"runtime jq contract failed: {result.get('reason')}"], ""
    return [], f"ok: {result.get('version')} ({result.get('executable')})"


def main() -> int:
    errors = []
    for rel in ("Dockerfile", "deploy/Dockerfile"):
        errors.extend(check_dockerfile(ROOT / rel))
    errors.extend(check_installer())
    runtime_errors, runtime_note = check_runtime_jq()
    errors.extend(runtime_errors)
    if errors:
        for err in errors:
            print(f"{PREFIX} FAIL: {err}", file=sys.stderr)
        return 1
    if runtime_note:
        print(f"{PREFIX} {runtime_note}")
    print(f"{PREFIX} OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())