"""Issue #7697：worker 预置 Gradle 8.13 / Android SDK 35 的预检与部署接线。

预检脚本是运行期唯一判定「环境可用 / 环境缺失」的 Contract：命中返回 0；缺失或存在
安装失败标记返回 1 + 结构化 env_missing，且必须快速返回（<10s），不能把环境缺失拖成
构建超时。安装脚本的失败路径要求显式 warning + 标记文件，禁止静默继续。
"""
import json
import os
import stat
import subprocess
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts" / "check_gradle_android_env.py"
INSTALL = ROOT / "scripts" / "install-android-toolchain.sh"
DOCKERFILE = ROOT / "deploy" / "Dockerfile"
COMPOSE = ROOT / "deploy" / "docker-compose.yml"
ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"


def _executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _java_home(tmp_path: Path, version: str = "17.0.13") -> Path:
    home = tmp_path / "java-home"
    _executable(
        home / "bin" / "java",
        f'#!/bin/sh\necho \'openjdk version "{version}" 2025-01-21\' >&2\n'
        'echo \'OpenJDK Runtime Environment\' >&2\n',
    )
    return home


def _toolchain_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    java_home = _java_home(tmp_path)
    gradle_home = tmp_path / "gradle-home"
    _executable(
        gradle_home / "wrapper" / "dists" / "gradle-8.13-all" / "54h0s9kvb6g2sinako7ub77ku"
        / "gradle-8.13" / "bin" / "gradle",
        "#!/bin/sh\necho 'Gradle 8.13'\n",
    )
    android_home = tmp_path / "android-sdk"
    (android_home / "platforms" / "android-35").mkdir(parents=True)
    (android_home / "platforms" / "android-35" / "android.jar").write_text("", encoding="utf-8")
    (android_home / "build-tools" / "35.0.0").mkdir(parents=True)
    (android_home / "build-tools" / "35.0.0" / "aapt2").write_text("", encoding="utf-8")
    _executable(
        android_home / "cmdline-tools" / "latest" / "bin" / "sdkmanager",
        "#!/bin/sh\necho '18.0'\n",
    )
    return java_home, gradle_home, android_home


def _check_env(tmp_path: Path, java_home: Path, gradle_home: Path, android_home: Path) -> dict:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "JAVA_HOME": str(java_home),
        "GRADLE_USER_HOME": str(gradle_home),
        "ANDROID_HOME": str(android_home),
        "ANDROID_SDK_ROOT": str(android_home),
    }
    return env


def _run_check(env: dict) -> tuple[subprocess.CompletedProcess, float]:
    start = time.monotonic()
    proc = subprocess.run(
        ["python3", str(CHECK), "--json"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    return proc, time.monotonic() - start


def test_preflight_reports_ok_when_toolchain_present(tmp_path):
    env = _check_env(tmp_path, *_toolchain_tree(tmp_path))

    proc, _ = _run_check(env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["status"] == "ok"
    assert data.get("code") != "env_missing"


def test_preflight_reports_env_missing_fast_when_artifacts_removed(tmp_path):
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)
    # 移除分发包与 SDK 产物，模拟未预置 / 镜像层失败后的环境。
    (gradle_home / "wrapper").rename(tmp_path / "removed-gradle")
    (android_home / "platforms").rename(tmp_path / "removed-platforms")
    (android_home / "cmdline-tools").rename(tmp_path / "removed-cmdline-tools")
    env = _check_env(tmp_path, java_home, gradle_home, android_home)

    proc, elapsed = _run_check(env)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["code"] == "env_missing"
    assert data["component"] in {"gradle", "android_sdk"}
    assert data["expected"]
    assert data.get("hint")
    assert elapsed < 10, f"预检耗时 {elapsed:.2f}s 超过 10s"


def test_preflight_fails_on_install_failure_marker_even_if_artifacts_exist(tmp_path):
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)
    (android_home / ".install-failed").write_text(
        "component=android_sdk\nexpected=android-35\nhint=simulated download failure\n",
        encoding="utf-8",
    )
    env = _check_env(tmp_path, java_home, gradle_home, android_home)

    proc, _ = _run_check(env)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["code"] == "env_missing"
    assert data["component"] == "android_sdk"
    assert data["expected"] == "android-35"
    assert "simulated download failure" in data["hint"]


def test_preflight_reports_insufficient_jdk_as_env_missing(tmp_path):
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)
    _java_home(tmp_path, version="11.0.24")  # 覆盖伪 JDK 输出为旧版本
    env = _check_env(tmp_path, java_home, gradle_home, android_home)

    proc, _ = _run_check(env)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["code"] == "env_missing"
    assert data["component"] == "jdk"
    assert data["expected"] == "17"


def test_install_script_fails_loudly_and_writes_marker(tmp_path):
    prefix = tmp_path / "opt"
    empty_src = tmp_path / "empty-src"
    empty_src.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "JAVA_HOME": str(tmp_path / "no-such-java"),
        "GRADLE_USER_HOME": str(prefix / "gradle-user-home"),
        "ANDROID_HOME": str(prefix / "android-sdk"),
        "HTTP_TIMEOUT": "1",
        "HTTP_RETRY": "1",
    }

    proc = subprocess.run(
        ["bash", str(INSTALL), "--src", str(empty_src), "--prefix", str(prefix)],
        env=env, capture_output=True, text=True, timeout=30,
    )

    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "warning:" in combined.lower(), combined
    marker = prefix / "android-sdk" / ".install-failed"
    assert marker.is_file(), "安装失败必须落标记文件，供运行期预检快速失败"
    content = marker.read_text(encoding="utf-8")
    assert "component=jdk" in content
    assert "expected=17" in content


def test_compose_worker_gets_android_toolchain_defaults_and_cache_volume():
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    worker = compose["services"]["grape-worker-server"]
    env = "\n".join(str(e) for e in worker["environment"])
    assert "GRADLE_USER_HOME=${GRADLE_USER_HOME:-/opt/gradle-user-home}" in env
    assert "ANDROID_HOME=${ANDROID_HOME:-/opt/android-sdk}" in env
    assert "ANDROID_SDK_ROOT=${ANDROID_SDK_ROOT:-/opt/android-sdk}" in env
    assert "GRADLE_DIST_URL=${GRADLE_DIST_URL:-}" in env
    assert "GRADLE_MIRROR=${GRADLE_MIRROR:-}" in env
    volumes = [str(v) for v in worker["volumes"]]
    assert "grape-gradle-cache:/opt/gradle-user-home" in volumes
    assert "grape-gradle-cache" in compose["volumes"]


def test_docker_entrypoint_exports_worker_defaults_and_warns_only_preflight():
    text = ENTRYPOINT.read_text(encoding="utf-8")
    assert 'export GRADLE_USER_HOME="${GRADLE_USER_HOME:-/opt/gradle-user-home}"' in text
    assert 'export ANDROID_HOME="${ANDROID_HOME:-/opt/android-sdk}"' in text
    assert 'export ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-$ANDROID_HOME}"' in text
    assert "check_gradle_android_env.py" in text
    assert "warning:" in text, "worker 启动预检失败只告警，不阻断启动"


def test_dockerfile_installs_jdk_and_android_toolchain_layer():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "openjdk-17-jdk-headless" in text
    assert "unzip" in text
    assert "ARG GRADLE_VERSION=8.13" in text
    assert "scripts/install-android-toolchain.sh" in text
    assert "ENV GRADLE_USER_HOME=/opt/gradle-user-home" in text
    assert "ENV ANDROID_HOME=/opt/android-sdk" in text
    assert "ENV ANDROID_SDK_ROOT=/opt/android-sdk" in text