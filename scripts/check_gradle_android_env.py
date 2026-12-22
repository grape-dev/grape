#!/usr/bin/env python3
"""Gradle / Android SDK 环境预检（Issue #7697）。

worker 上 Android 构建（./gradlew :androidApp:testDebugUnitTest）依赖本地已预置的
Gradle 8.13 分发包与 Android SDK 35。缺失时必须在预检阶段给出结构化 env_missing，
而不是跑满构建超时记 BLOCKED。

退出码：0 可用；1 环境缺失（code=env_missing）；2 参数或内部错误。

用法：
    python3 scripts/check_gradle_android_env.py
    python3 scripts/check_gradle_android_env.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

DEFAULT_GRADLE_VERSION = "8.13"
DEFAULT_COMPILE_SDK = "35"
DEFAULT_BUILD_TOOLS = "35.0.0"
DEFAULT_JAVA_MAJOR = 17
DEFAULT_GRADLE_USER_HOME = "/opt/gradle-user-home"
DEFAULT_ANDROID_HOME = "/opt/android-sdk"
FAILURE_MARKER = ".install-failed"


def _java_binary() -> str:
    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        cand = Path(java_home) / "bin" / "java"
        return str(cand) if cand.is_file() and os.access(cand, os.X_OK) else ""
    return shutil.which("java") or ""


def _java_major(java: str) -> int | None:
    try:
        proc = subprocess.run(
            [java, "-version"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = proc.stdout + proc.stderr
    m = re.search(r'version\s+"(\d+)', out)
    return int(m.group(1)) if m else None


def _read_marker(android_home: Path) -> dict[str, str] | None:
    marker = android_home / FAILURE_MARKER
    if not marker.is_file():
        return None
    data: dict[str, str] = {}
    try:
        for line in marker.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                data[key.strip()] = value.strip()
    except OSError:
        pass
    return data


def _gradle_dist_present(gradle_home: Path, version: str) -> bool:
    dists = gradle_home / "wrapper" / "dists"
    candidates = []
    if dists.is_dir():
        candidates.extend(dists.glob(f"gradle-{version}-*/**/gradle-{version}/bin/gradle"))
    candidates.append(gradle_home / f"gradle-{version}" / "bin" / "gradle")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return True
    return False


def _dist_url_reachable(url: str, timeout: float) -> bool:
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except Exception:
        return False


def _build_tools_present(android_home: Path, build_tools: str) -> bool:
    base = android_home / "build-tools"
    if not base.is_dir():
        return False
    if (base / build_tools).is_dir():
        return True
    major = build_tools.split(".", 1)[0]
    return any(d.is_dir() and d.name.startswith(f"{major}.") for d in base.iterdir())


def diagnose() -> dict:
    gradle_home = Path(os.environ.get("GRADLE_USER_HOME") or DEFAULT_GRADLE_USER_HOME)
    android_home = Path(
        os.environ.get("ANDROID_HOME")
        or os.environ.get("ANDROID_SDK_ROOT")
        or DEFAULT_ANDROID_HOME
    )
    gradle_version = os.environ.get("GRADLE_VERSION") or DEFAULT_GRADLE_VERSION
    compile_sdk = os.environ.get("ANDROID_COMPILE_SDK") or DEFAULT_COMPILE_SDK
    build_tools = os.environ.get("ANDROID_BUILD_TOOLS") or DEFAULT_BUILD_TOOLS
    java_required = int(os.environ.get("JAVA_MIN_MAJOR") or DEFAULT_JAVA_MAJOR)

    def missing(component: str, expected: str, hint: str) -> dict:
        return {
            "status": "env_missing",
            "code": "env_missing",
            "component": component,
            "expected": expected,
            "hint": hint,
            "gradle_user_home": str(gradle_home),
            "android_home": str(android_home),
        }

    marker = _read_marker(android_home)
    if marker is not None:
        component = marker.get("component") or "android_sdk"
        expected = marker.get("expected") or (
            compile_sdk if component == "android_sdk" else gradle_version
        )
        hint = marker.get("hint") or "toolchain install failed at build time"
        return missing(component, expected, f"install failed marker present: {hint}")

    java = _java_binary()
    if not java:
        return missing("jdk", str(java_required), "java not found; set JAVA_HOME or install OpenJDK 17")
    major = _java_major(java)
    if major is None or major < java_required:
        return missing(
            "jdk",
            str(java_required),
            f"java at {java} reported major {major}; OpenJDK {java_required}+ required",
        )

    if not _gradle_dist_present(gradle_home, gradle_version):
        dist_url = os.environ.get("GRADLE_DIST_URL", "").strip()
        reachable = False
        if dist_url:
            try:
                probe_timeout = min(float(os.environ.get("GRADLE_PROBE_TIMEOUT", "5")), 9.0)
            except ValueError:
                probe_timeout = 5.0
            reachable = _dist_url_reachable(dist_url, probe_timeout)
        if not reachable:
            return missing(
                "gradle",
                gradle_version,
                f"Gradle {gradle_version} not found under {gradle_home}/wrapper/dists; "
                "run scripts/install-android-toolchain.sh or set GRADLE_DIST_URL to a reachable mirror",
            )

    if not (android_home / "platforms" / f"android-{compile_sdk}").is_dir():
        return missing(
            "android_sdk",
            f"android-{compile_sdk}",
            f"Android platform {compile_sdk} missing under {android_home}/platforms; "
            "run scripts/install-android-toolchain.sh",
        )
    if not _build_tools_present(android_home, build_tools):
        return missing(
            "android_sdk",
            f"build-tools {build_tools}",
            f"Android build-tools {build_tools}.* missing under {android_home}/build-tools; "
            "run scripts/install-android-toolchain.sh",
        )

    return {
        "status": "ok",
        "code": "ok",
        "java": java,
        "java_major": major,
        "gradle_version": gradle_version,
        "gradle_user_home": str(gradle_home),
        "android_home": str(android_home),
        "compile_sdk": compile_sdk,
        "build_tools": build_tools,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gradle / Android SDK 环境预检（Issue #7697）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    try:
        info = diagnose()
    except Exception as exc:  # 内部错误独立于环境缺失，避免误报为 env_missing
        if args.json:
            print(json.dumps({"status": "error", "detail": str(exc)}, ensure_ascii=False))
        else:
            print(f"preflight error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(f"status         : {info['status']}")
        if info.get("component"):
            print(f"component      : {info['component']}")
            print(f"expected       : {info['expected']}")
            print(f"hint           : {info['hint']}")
        else:
            print(f"java           : {info['java']} (major {info['java_major']})")
            print(f"gradle         : {info['gradle_version']}")
            print(f"android sdk    : {info['android_home']} (android-{info['compile_sdk']})")

    if info["status"] == "ok":
        return 0
    return 1 if info.get("code") == "env_missing" else 2


if __name__ == "__main__":
    raise SystemExit(main())