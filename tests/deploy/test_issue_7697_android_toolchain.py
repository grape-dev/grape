"""Issue #7697：worker 预置 Gradle 8.13 / Android SDK 35 的预检与部署接线。

预检脚本是运行期唯一判定「环境可用 / 环境缺失」的 Contract：命中返回 0；缺失或存在
安装失败标记返回 1 + 结构化 env_missing，且必须快速返回（<10s），不能把环境缺失拖成
构建超时。安装脚本的失败路径要求显式 warning + 标记文件，禁止静默继续。

镜像接线的判据不是源码子串：这里按镜像布局物化 `$APP_ROOT/scripts` 与入口脚本后
真实执行入口，看预检是否被调用；Dockerfile 的版本口径按 ARG/ENV 求值后与安装脚本、
预检三处对齐。
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import zipfile
from pathlib import Path

import pytest
import yaml

from src.domains.runtime.engine.dependency_check import (
    DependencyError,
    validate_workspace_execution_env,
)

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts" / "check_gradle_android_env.py"
INSTALL = ROOT / "scripts" / "install-android-toolchain.sh"
PREFLIGHT_HELPER = ROOT / "scripts" / "android_preflight.sh"
HOSTED_ENTRYPOINT = ROOT / "deploy" / "hosted" / "entrypoint.sh"
DOCKER_ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"
DEPLOY_DOCKERFILE = ROOT / "deploy" / "Dockerfile"
ROOT_DOCKERFILE = ROOT / "Dockerfile"
DEPLOY_COMPOSE = ROOT / "deploy" / "docker-compose.yml"
COMPOSE = ROOT / "compose.yaml"

GRADLE_DIST_DIR = "https://services.gradle.org/distributions"

_ARG_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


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


def _gradle_hash(url: str) -> str:
    """Gradle wrapper 的缓存目录名：分发包 URL 的 md5 按 base36 编码。"""
    n = int.from_bytes(hashlib.md5(url.encode()).digest(), "big")
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while n:
        n, r = divmod(n, 36)
        out = digits[r] + out
    return out or "0"


def _toolchain_tree(
    tmp_path: Path,
    *,
    gradle_version: str = "8.13",
    gradle_dist: str = "gradle-8.13-all",
    compile_sdk: str = "35",
    build_tools: str = "35.0.0",
    ok_marker: bool = True,
) -> tuple[Path, Path, Path]:
    java_home = _java_home(tmp_path)
    gradle_home = tmp_path / "gradle-home"
    gradle_zip = f"{gradle_dist}.zip"
    hash_dir = (
        gradle_home / "wrapper" / "dists" / gradle_dist
        / _gradle_hash(f"{GRADLE_DIST_DIR}/{gradle_zip}")
    )
    _executable(hash_dir / f"gradle-{gradle_version}" / "bin" / "gradle", "#!/bin/sh\necho 'Gradle'\n")
    if ok_marker:
        (hash_dir / f"{gradle_zip}.ok").write_text("", encoding="utf-8")
    android_home = tmp_path / "android-sdk"
    (android_home / "platforms" / f"android-{compile_sdk}").mkdir(parents=True, exist_ok=True)
    (android_home / "platforms" / f"android-{compile_sdk}" / "android.jar").write_text("", encoding="utf-8")
    (android_home / "build-tools" / build_tools).mkdir(parents=True, exist_ok=True)
    (android_home / "build-tools" / build_tools / "aapt2").write_text("", encoding="utf-8")
    _executable(
        android_home / "cmdline-tools" / "latest" / "bin" / "sdkmanager",
        "#!/bin/sh\necho '18.0'\n",
    )
    return java_home, gradle_home, android_home


def _check_env(java_home: Path, gradle_home: Path, android_home: Path, **extra: str) -> dict:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "JAVA_HOME": str(java_home),
        "GRADLE_USER_HOME": str(gradle_home),
        "ANDROID_HOME": str(android_home),
        "ANDROID_SDK_ROOT": str(android_home),
    }
    env.update(extra)
    return env


def _run_check(env: dict) -> tuple[subprocess.CompletedProcess, float]:
    start = time.monotonic()
    proc = subprocess.run(
        ["python3", str(CHECK), "--json"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    return proc, time.monotonic() - start


def _zip_archive(path: Path, entries: dict[str, tuple[bytes, int]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, (content, mode) in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | mode) << 16
            zf.writestr(info, content)
    return path


def _dockerfile_scope(path: Path, build_args: dict[str, str] | None = None) -> tuple[dict, dict]:
    """按 Docker 语义求 ARG/ENV：ARG 取 build-arg 覆盖或默认值，ENV 用当时可见的值展开。"""
    overrides = dict(build_args or {})
    args: dict[str, str] = {}
    envs: dict[str, str] = {}

    def expand(value: str, scope: dict[str, str]) -> str:
        def repl(match: re.Match) -> str:
            name, default = match.group(1), match.group(2)
            current = scope.get(name, "")
            return current if current else (default or "")
        return _ARG_REF.sub(repl, value)

    lines = path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        while text.endswith("\\"):
            text = text[:-1].rstrip()
            if i < len(lines):
                text = f"{text} {lines[i].strip()}"
                i += 1
        if text.startswith("ARG "):
            for token in text[4:].split():
                name, _, default = token.partition("=")
                if not name:
                    continue
                if name in overrides:
                    args[name] = overrides[name]
                else:
                    args[name] = expand(default, {**args, **envs})
        elif text.startswith("ENV "):
            scope = {**args, **envs}
            for token in text[4:].split():
                if "=" not in token:
                    continue
                name, _, value = token.partition("=")
                envs[name] = expand(value, scope)
                scope[name] = envs[name]
    return args, envs


def test_preflight_reports_ok_when_toolchain_present(tmp_path):
    env = _check_env(*_toolchain_tree(tmp_path))

    proc, _ = _run_check(env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["status"] == "ok"


def test_preflight_reports_env_missing_fast_when_artifacts_removed(tmp_path):
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)
    # 移除分发包与 SDK 产物，模拟未预置 / 镜像层失败后的环境。
    (gradle_home / "wrapper").rename(tmp_path / "removed-gradle")
    (android_home / "platforms").rename(tmp_path / "removed-platforms")
    (android_home / "cmdline-tools").rename(tmp_path / "removed-cmdline-tools")

    proc, elapsed = _run_check(_check_env(java_home, gradle_home, android_home))

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["code"] == "env_missing"
    assert data["component"] in {"gradle", "android_sdk"}
    assert data["expected"] and data["hint"]
    assert elapsed < 10, f"预检耗时 {elapsed:.2f}s 超过 10s"


def test_preflight_rejects_dist_dir_without_ok_marker(tmp_path):
    # 解包中断只剩半个树：目录 glob 命中但没有 .ok，gradlew 仍会重新下载——
    # 预检必须报缺失，否则把「会重新下载」误判成「可用」。
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path, ok_marker=False)

    proc, _ = _run_check(_check_env(java_home, gradle_home, android_home))

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["code"] == "env_missing"
    assert data["component"] == "gradle"
    assert ".ok" in data["hint"]


def test_preflight_honours_env_versions(tmp_path):
    # 预检只读 ENV：镜像用 build-arg 改了 SDK/版本后，判定必须跟着走，
    # 而不是回落到脚本里的默认值（否则环境已装好却报 env_missing）。
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)

    proc, _ = _run_check(_check_env(java_home, gradle_home, android_home, ANDROID_COMPILE_SDK="36"))

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["component"] == "android_sdk"
    assert data["expected"] == "android-36"


def test_preflight_fails_on_install_failure_marker_even_if_artifacts_exist(tmp_path):
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)
    (android_home / ".install-failed").write_text(
        "component=android_sdk\nexpected=android-35\nhint=simulated download failure\n",
        encoding="utf-8",
    )

    proc, _ = _run_check(_check_env(java_home, gradle_home, android_home))

    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["code"] == "env_missing"
    assert data["component"] == "android_sdk"
    assert data["expected"] == "android-35"
    assert "simulated download failure" in data["hint"]


def test_preflight_reports_insufficient_jdk_as_env_missing(tmp_path):
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)
    _java_home(tmp_path, version="11.0.24")  # 覆盖伪 JDK 输出为旧版本

    proc, _ = _run_check(_check_env(java_home, gradle_home, android_home))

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


@pytest.mark.skipif(shutil.which("unzip") is None, reason="installer prefers unzip to restore exec bits")
@pytest.mark.parametrize("archive", ["gradle-8.13-all.zip", "gradle-8.13-bin.zip"])
def test_install_script_writes_wrapper_layout_preflight_accepts(tmp_path, archive):
    """离线归档 → wrapper 缓存 → 预检判可用，三段口径一致。

    缓存目录名必须由**实际使用的归档**推导：用 all.zip 的 URL 配 bin.zip 的归档
    会落到另一个 hash 目录，gradlew 按自己的 distributionUrl 找不到缓存、重新下载。
    """
    src = tmp_path / "archives"
    _zip_archive(src / archive, {"gradle-8.13/bin/gradle": (b"#!/bin/sh\necho 'Gradle 8.13'\n", 0o755)})
    _zip_archive(
        src / "commandlinetools-linux-999_latest.zip",
        {
            "cmdline-tools/bin/sdkmanager": (
                b"#!/bin/sh\n"
                b'if [ "$1" = "--licenses" ]; then exit 0; fi\n'
                b'mkdir -p "$ANDROID_HOME/platforms/android-35" "$ANDROID_HOME/build-tools/35.0.0"\n'
                b"exit 0\n",
                0o755,
            )
        },
    )
    prefix = tmp_path / "opt"
    java_home = _java_home(tmp_path)
    env = _check_env(java_home, prefix / "gradle-user-home", prefix / "android-sdk")

    proc = subprocess.run(
        ["bash", str(INSTALL), "--src", str(src), "--prefix", str(prefix)],
        env=env, capture_output=True, text=True, timeout=60,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    dist_dir = prefix / "gradle-user-home" / "wrapper" / "dists" / archive[: -len(".zip")]
    expected_hash = _gradle_hash(f"{GRADLE_DIST_DIR}/{archive}")
    assert (dist_dir / expected_hash / f"{archive}.ok").is_file()
    assert (dist_dir / expected_hash / "gradle-8.13" / "bin" / "gradle").is_file()

    checked, _ = _run_check(env)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert json.loads(checked.stdout)["status"] == "ok"

    # 幂等：已装且带 .ok 时不重装（重复执行只在缓存上空转）。
    again = subprocess.run(
        ["bash", str(INSTALL), "--src", str(src), "--prefix", str(prefix)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert again.returncode == 0, again.stdout + again.stderr
    assert "跳过" in again.stdout


def test_install_script_rejects_arch_mismatch(tmp_path):
    """--arch 不是装饰参数：显式值与主机架构不一致时拒绝安装。"""
    host = subprocess.run(["uname", "-m"], capture_output=True, text=True, timeout=10).stdout.strip()
    wrong = "linux-arm64" if host in {"x86_64", "amd64"} else "linux-x64"
    java_home = _java_home(tmp_path)

    proc = subprocess.run(
        ["bash", str(INSTALL), "--src", str(tmp_path), "--prefix", str(tmp_path / "opt"), "--arch", wrong],
        env=_check_env(java_home, tmp_path / "gh", tmp_path / "ah"),
        capture_output=True, text=True, timeout=30,
    )

    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "--arch" in proc.stderr


def _materialize_app_root(tmp_path: Path, marker: Path) -> Path:
    """按镜像布局物化 $APP_ROOT/scripts：helper 就是仓库里的那份，预检换成可观测桩。"""
    app_root = tmp_path / "app"
    scripts = app_root / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(PREFLIGHT_HELPER, scripts / "android_preflight.sh")
    (scripts / "check_gradle_android_env.py").write_text(
        "import json, os, sys\n"
        "with open(os.environ['STUB_MARKER'], 'a', encoding='utf-8') as fh:\n"
        "    fh.write('preflight ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps({'status': 'env_missing', 'code': 'env_missing',\n"
        "                  'component': 'jdk', 'expected': '17', 'hint': 'stub'}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    return app_root


def test_deploy_entrypoint_runs_worker_preflight(tmp_path):
    """deploy/Dockerfile 的真实入口（托管引导）必须执行 worker 预检。

    入口在非托管形态会 `exec "$@"` 提前交回 CMD，预检若放在托管分支之后永不执行；
    这里用非托管形态 + 桩预检跑真实入口，断言被调用且只告警。
    """
    marker = tmp_path / "preflight.log"
    app_root = _materialize_app_root(tmp_path, marker)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "GRAPE_HOSTED_BOOTSTRAP": "0",
        "GRAPE_APP_ROOT": str(app_root),
        "GRAPE_PROCESS_ROLE": "worker",
        "STUB_MARKER": str(marker),
    }

    proc = subprocess.run(
        ["bash", str(HOSTED_ENTRYPOINT), "/bin/true"],
        env=env, capture_output=True, text=True, timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert marker.is_file(), "worker 角色必须在托管惰性短路之前执行预检"
    assert "preflight --json" in marker.read_text(encoding="utf-8")
    assert "warning: android toolchain preflight failed" in proc.stderr


def test_deploy_entrypoint_skips_preflight_for_other_roles(tmp_path):
    marker = tmp_path / "preflight.log"
    app_root = _materialize_app_root(tmp_path, marker)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "GRAPE_HOSTED_BOOTSTRAP": "0",
        "GRAPE_APP_ROOT": str(app_root),
        "GRAPE_PROCESS_ROLE": "server",
        "STUB_MARKER": str(marker),
    }

    proc = subprocess.run(
        ["bash", str(HOSTED_ENTRYPOINT), "/bin/true"],
        env=env, capture_output=True, text=True, timeout=30,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not marker.exists(), "非 worker 角色不应执行工具链预检"


def test_preflight_helper_warns_without_blocking(tmp_path):
    """helper 的契约：非 worker 空操作；脚本缺失/预检失败都只告警，恒返回 0。"""
    marker = tmp_path / "preflight.log"
    app_root = _materialize_app_root(tmp_path, marker)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GRAPE_APP_ROOT": str(app_root),
        "STUB_MARKER": str(marker),
    }

    failing = subprocess.run(
        ["bash", "-c", '. "$GRAPE_APP_ROOT/scripts/android_preflight.sh"; android_toolchain_preflight worker'],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert failing.returncode == 0, failing.stdout + failing.stderr
    assert marker.is_file()
    assert "warning: android toolchain preflight failed" in failing.stderr

    (app_root / "scripts" / "check_gradle_android_env.py").unlink()
    missing = subprocess.run(
        ["bash", "-c", '. "$GRAPE_APP_ROOT/scripts/android_preflight.sh"; android_toolchain_preflight worker'],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert "preflight missing at" in missing.stderr

    skipped = subprocess.run(
        ["bash", "-c", '. "$GRAPE_APP_ROOT/scripts/android_preflight.sh"; android_toolchain_preflight server'],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert skipped.returncode == 0
    assert skipped.stderr == ""


def test_docker_entrypoint_delegates_to_shared_helper():
    """root Dockerfile 的入口不能按入口目录相对定位（入口在 /app，相对 ../scripts 指到 /scripts）。

    该入口在测试里无法整段执行（会 mkdir /app 并校验卷属主），因此断言委托关系，
    语义由 helper 契约用例覆盖。
    """
    text = DOCKER_ENTRYPOINT.read_text(encoding="utf-8")
    assert '"${GRAPE_APP_ROOT:-/app}/scripts/android_preflight.sh"' in text
    assert 'android_toolchain_preflight "$ROLE"' in text
    assert "_ENTRY_DIR" not in text


def test_deploy_dockerfile_exports_build_args_to_runtime(tmp_path):
    """build-arg 改了版本/SDK 后，运行期 ENV 必须同值，否则预检按默认值误报 env_missing。"""
    _, defaults = _dockerfile_scope(DEPLOY_DOCKERFILE)
    assert defaults["GRADLE_VERSION"] == "8.13"
    assert defaults["ANDROID_COMPILE_SDK"] == "35"
    assert defaults["ANDROID_BUILD_TOOLS"] == "35.0.0"

    overrides = {"GRADLE_VERSION": "8.12", "ANDROID_COMPILE_SDK": "36", "ANDROID_BUILD_TOOLS": "36.0.0"}
    _, overridden = _dockerfile_scope(DEPLOY_DOCKERFILE, overrides)
    assert {k: overridden[k] for k in overrides} == overrides

    # 覆盖后的口径与安装层/预检一致：按 8.12/36 建树，用覆盖后的 ENV 跑预检应判可用。
    java_home, gradle_home, android_home = _toolchain_tree(
        tmp_path, gradle_version="8.12", gradle_dist="gradle-8.12-all",
        compile_sdk="36", build_tools="36.0.0",
    )
    proc, _ = _run_check(
        _check_env(
            java_home, gradle_home, android_home,
            GRADLE_VERSION=overridden["GRADLE_VERSION"],
            ANDROID_COMPILE_SDK=overridden["ANDROID_COMPILE_SDK"],
            ANDROID_BUILD_TOOLS=overridden["ANDROID_BUILD_TOOLS"],
        )
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _android_workspace(tmp_path: Path, plugin: str = "com.android.application") -> Path:
    ws = tmp_path / "ws"
    (ws / "androidApp").mkdir(parents=True)
    (ws / "androidApp" / "build.gradle").write_text(
        f"plugins {{\n    id '{plugin}' version '8.7.0'\n}}\n", encoding="utf-8")
    return ws


def _missing_toolchain_env(tmp_path: Path) -> dict:
    java_home, gradle_home, android_home = _toolchain_tree(tmp_path)
    (gradle_home / "wrapper").rename(tmp_path / "removed-gradle")
    return _check_env(java_home, gradle_home, android_home)


def test_task_preflight_fails_fast_when_android_toolchain_missing(tmp_path):
    """Android 构建任务缺工具链必须在启动前失败，而不是跑满构建超时。

    这是运行期唯一的消费点：入口上的预检只写告警，任务路径消费预检退出码，
    缺失时报 env_missing 并把 component/expected/hint 带进失败原因。
    """
    ws = _android_workspace(tmp_path)

    with pytest.raises(DependencyError) as excinfo:
        validate_workspace_execution_env(
            {"id": "t-7697", "agent_type": "coding", "cwd": str(ws)},
            _missing_toolchain_env(tmp_path))

    message = str(excinfo.value)
    assert "code=env_missing" in message
    assert "component=gradle" in message
    assert "expected=8.13" in message


def test_task_preflight_accepts_android_workspace_with_toolchain(tmp_path):
    ws = _android_workspace(tmp_path)

    validate_workspace_execution_env(
        {"id": "t-7697", "agent_type": "coding", "cwd": str(ws)},
        _check_env(*_toolchain_tree(tmp_path)))


def test_task_preflight_ignores_non_android_gradle_workspace(tmp_path):
    """普通 JVM Gradle 工程不需要 Android SDK：缺 SDK 不得拦掉它的任务。"""
    ws = _android_workspace(tmp_path, plugin="java-library")

    validate_workspace_execution_env(
        {"id": "t-7697", "agent_type": "coding", "cwd": str(ws)},
        _missing_toolchain_env(tmp_path))


def _alias_workspace(tmp_path: Path, plugin: str = "com.android.application",
                     key: str = "android-application",
                     accessor: str = "android.application") -> Path:
    """Android 插件经版本目录别名声明：构建脚本里没有字面量插件 id 的形态。

    与 Issue #7697 的复现仓库同形：根 gradle/libs.versions.toml 定义插件；共享模块
    samples/build.gradle.kts 只声明非 Android 别名，Android 插件落在更深一层的
    samples/androidApp/build.gradle.kts。
    """
    ws = tmp_path / "ws"
    (ws / "gradle").mkdir(parents=True)
    (ws / "gradle" / "libs.versions.toml").write_text(
        "[versions]\nagp = \"8.7.0\"\nkotlin = \"2.0.21\"\n\n"
        "[plugins]\n"
        "kotlinAndroid = { id = \"org.jetbrains.kotlin.android\", version.ref = \"kotlin\" }\n"
        f"{key} = {{ id = \"{plugin}\", version.ref = \"agp\" }}\n",
        encoding="utf-8")
    (ws / "samples" / "androidApp").mkdir(parents=True)
    (ws / "samples" / "build.gradle.kts").write_text(
        "plugins {\n    alias(libs.plugins.kotlinAndroid)\n}\n", encoding="utf-8")
    (ws / "samples" / "androidApp" / "build.gradle.kts").write_text(
        f"plugins {{\n    alias(libs.plugins.{accessor})\n}}\n", encoding="utf-8")
    return ws


def test_task_preflight_fails_fast_for_version_catalog_alias_workspace(tmp_path):
    """别名形态的 Android 工作区同样要在启动前失败，否则缺工具链仍落回构建超时。"""
    ws = _alias_workspace(tmp_path)

    with pytest.raises(DependencyError) as excinfo:
        validate_workspace_execution_env(
            {"id": "t-7697", "agent_type": "coding", "cwd": str(ws)},
            _missing_toolchain_env(tmp_path))

    message = str(excinfo.value)
    assert "code=env_missing" in message
    assert "component=gradle" in message


def test_task_preflight_ignores_alias_whose_catalog_id_is_a_jvm_plugin(tmp_path):
    """判据是目录里登记的插件 id，不是别名长相：别名叫 android 但 id 是 JVM 插件时不得拦任务。"""
    ws = _alias_workspace(tmp_path, plugin="java-library", key="android", accessor="android")

    validate_workspace_execution_env(
        {"id": "t-7697", "agent_type": "coding", "cwd": str(ws)},
        _missing_toolchain_env(tmp_path))


def _run_block_with(text: str, needle: str) -> str:
    """返回包含 needle 的 RUN 指令（续行拼接、去注释），用于断言该层内的条件。"""
    for block in text.split("\nRUN "):
        lines = [ln for ln in block.splitlines() if not ln.lstrip().startswith("#")]
        joined = " ".join(ln.rstrip(" \\") for ln in lines)
        if needle in joined:
            return joined
    raise AssertionError(f"RUN layer containing {needle!r} not found")


def test_deploy_dockerfile_gates_toolchain_on_role():
    """非 worker 镜像不该装 JDK/SDK：默认仍按 worker（compose 共用该镜像），可 build-arg 关掉。"""
    args, _ = _dockerfile_scope(DEPLOY_DOCKERFILE)
    assert args["GRAPE_PROCESS"] == "worker"

    text = DEPLOY_DOCKERFILE.read_text(encoding="utf-8")
    gate = '"${GRAPE_PROCESS}" = "worker"'
    assert gate in _run_block_with(text, "openjdk-17-jdk-headless")
    assert gate in _run_block_with(text, "install-android-toolchain.sh --prefix /opt")


def test_root_dockerfile_worker_layer_matches_deploy_defaults():
    """compose.yaml worker 用 root Dockerfile；工具链层默认开关与应用的用户/落点必须齐备。"""
    args, env = _dockerfile_scope(ROOT_DOCKERFILE)
    assert args["INSTALL_ANDROID_TOOLCHAIN"] == "true"
    assert env["GRADLE_USER_HOME"] == "/opt/gradle-user-home"
    assert env["ANDROID_HOME"] == "/opt/android-sdk"
    assert env["ANDROID_SDK_ROOT"] == "/opt/android-sdk"
    assert env["GRADLE_VERSION"] == "8.13"
    assert env["ANDROID_COMPILE_SDK"] == "35"


def test_both_images_put_toolchain_bin_on_path():
    """安装脚本把 gradle/sdkmanager 软链到 /opt/bin；镜像 PATH 不含它，这两条软链就不可达。"""
    for dockerfile in (DEPLOY_DOCKERFILE, ROOT_DOCKERFILE):
        text = dockerfile.read_text(encoding="utf-8")
        assert re.search(r"(?:^|\s)PATH=/opt/bin(?::|\s|$)", text, re.MULTILINE), dockerfile.name


def test_deploy_compose_worker_injects_preflight_inputs_only():
    compose = yaml.safe_load(DEPLOY_COMPOSE.read_text(encoding="utf-8"))
    worker = compose["services"]["grape-worker-server"]
    env = "\n".join(str(item) for item in worker["environment"])
    assert "GRADLE_USER_HOME=${GRADLE_USER_HOME:-/opt/gradle-user-home}" in env
    assert "ANDROID_HOME=${ANDROID_HOME:-/opt/android-sdk}" in env
    assert "ANDROID_SDK_ROOT=${ANDROID_SDK_ROOT:-/opt/android-sdk}" in env
    assert "GRADLE_VERSION=${GRADLE_VERSION:-8.13}" in env
    assert "ANDROID_COMPILE_SDK=${ANDROID_COMPILE_SDK:-35}" in env
    assert "ANDROID_BUILD_TOOLS=${ANDROID_BUILD_TOOLS:-35.0.0}" in env
    # 无运行期消费点的键不得注入（下载端点/超时重试/无消费者的镜像源）。
    for unused in ("GRADLE_MIRROR", "GRADLE_DIST_URL", "ANDROID_CMDLINE_TOOLS_URL", "HTTP_TIMEOUT", "HTTP_RETRY"):
        assert unused not in env
    volumes = [str(v) for v in worker["volumes"]]
    assert "grape-gradle-cache:/opt/gradle-user-home" in volumes
    assert "grape-gradle-cache" in compose["volumes"]


def test_compose_worker_mounts_writable_gradle_cache():
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    worker = compose["services"]["worker"]
    volumes = [str(v) for v in worker["volumes"]]
    assert "grape-gradle-cache:/opt/gradle-user-home" in volumes
    assert "grape-gradle-cache" in compose["volumes"]