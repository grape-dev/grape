#!/usr/bin/env python3
from __future__ import annotations

import os
import subprocess
import sys

REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

PATH_ENV_KEYS = frozenset({"GRAPE_SRC_DIR"})
_USAGE = "Usage: python3 scripts/atom_selfcheck.py --env KEY=VALUE [--env KEY=VALUE ...] -- <command>"


def anchor_env(extra_env: dict | None, repo_root: str = REPO_ROOT) -> dict:
    anchored: dict = {}
    for key, value in (extra_env or {}).items():
        if _should_anchor(key, value, repo_root):
            anchored[key] = os.path.normpath(os.path.join(repo_root, value))
        else:
            anchored[key] = value
    return anchored


def _should_anchor(key: str, value, repo_root: str) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if "://" in value:
        return False
    if os.path.isabs(value):
        return False
    if key in PATH_ENV_KEYS:
        return True
    return os.path.exists(os.path.join(repo_root, value))


def run_case(
    name: str,
    command: list[str] | str,
    extra_env: dict | None = None,
    cwd: str | None = None,
    timeout: float = 120.0,
) -> dict:
    merged_env = dict(os.environ)
    merged_env.update(anchor_env(extra_env))
    proc = subprocess.run(
        command,
        cwd=cwd or REPO_ROOT,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return {
        "name": name,
        "command": command,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "passed": proc.returncode == 0,
        "env": {k: v for k, v in (extra_env or {}).items()},
    }


def run_all(cases: list[dict]) -> int:
    failures = []
    for case in cases:
        result = run_case(**case)
        status = "PASS" if result["passed"] else "FAIL"
        print(f"[{status}] {result['name']} (rc={result['returncode']})")
        if not result["passed"]:
            failures.append(result["name"])
            if result["stderr"]:
                print(result["stderr"], file=sys.stderr)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra_env: dict = {}
    command: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--env" and i + 1 < len(argv):
            key, _, value = argv[i + 1].partition("=")
            extra_env[key] = value
            i += 2
        elif argv[i] == "--":
            command = argv[i + 1:]
            break
        else:
            i += 1
    if not command:
        print(_USAGE)
        return 2
    result = run_case("cli", command, extra_env=extra_env)
    print(result["stdout"], end="")
    if result["stderr"]:
        print(result["stderr"], file=sys.stderr, end="")
    return result["returncode"]


if __name__ == "__main__":
    raise SystemExit(main())
