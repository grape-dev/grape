"""Issue #6568：JDK 17 供给的源级守卫（install-worker.sh / deploy/Dockerfile）。

文本守卫（对齐 test_install_scripts_python_sync.py / test_worker_deps_lists_sync.py
的源级比对思路）：JDK 17 供给链路分散在三处静态产物——镜像（Dockerfile）、安装器
（install-worker.sh）、会话注入（workspace_cache_env.py，行为已由
tests/runtime/test_issue_6568_jdk_env.py 覆盖）。本文件钉住前两处的关键语义：

- install-worker.sh 必须含 JDK 探测/清单函数与 ``jdk-versions`` 清单文件写入
  （root 安装 best-effort，非 root 只提示）；
- Dockerfile 必须安装 headless JDK 包、构建期回显 ``java -version``、并把
  JDK17 稳定路径暴露为 ``GRAPE_JDK_CANDIDATE`` 环境变量。

任一处被误删（改名重构 / 依赖裁剪）即红，防止「JDK 供给被静默拆掉」的回归。
"""
import os
import re

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
_INSTALL_SH = os.path.join(_ROOT, "scripts", "install-worker.sh")
_DOCKERFILE = os.path.join(_ROOT, "deploy", "Dockerfile")


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_install_worker_sh_has_jdk_inventory():
    src = _read(_INSTALL_SH)
    assert "jdk-versions" in src, (
        "install-worker.sh lost the JDK inventory file (jdk-versions) -- "
        "sessions can no longer discover installed JDK versions (Issue #6568)")
    for fn in ("install_jdk17", "write_jdk_list", "_jdk_version_of"):
        assert re.search(rf"\b{fn}\s*\(\)", src), (
            f"install-worker.sh lost the JDK function {fn} -- JDK 17 supply "
            f"chain broken (Issue #6568)")
    assert "openjdk-17-jdk-headless" in src, (
        "install-worker.sh lost the openjdk-17-jdk-headless install path -- "
        "root installs no longer provision JDK 17 (Issue #6568)")
    # 清单写入必须限 best-effort（安装器不得因 JDK 缺失整体失败）
    assert re.search(r"^install_jdk17$", src, re.MULTILINE), (
        "install-worker.sh must call install_jdk17 non-fatally "
        "(best-effort, same tier as bwrap/sshpass)")


def test_install_worker_sh_jdk_list_sorted_numeric():
    src = _read(_INSTALL_SH)
    assert "sort -n" in src, (
        "jdk-versions list must be sorted numerically (version order, not "
        "lexicographic) for consumers picking the highest JDK")


def test_dockerfile_installs_jdk17_headless():
    src = _read(_DOCKERFILE)
    assert re.search(r"(default-jdk-headless|openjdk-17)", src), (
        "deploy/Dockerfile no longer installs a JDK 17 package -- container "
        "workers regress to host-default JDK for target=17 mvn gates (Issue #6568)")
    assert "java -version" in src, (
        "deploy/Dockerfile must self-verify the JDK at build time "
        "(java -version) so a missing JDK fails the image build, not the task")


def test_dockerfile_exposes_jdk_candidate_env():
    src = _read(_DOCKERFILE)
    assert "GRAPE_JDK_CANDIDATE" in src, (
        "deploy/Dockerfile lost GRAPE_JDK_CANDIDATE -- sessions in the "
        "container can no longer locate the JDK 17 home (Issue #6568)")
    assert "${TARGETARCH" in src, (
        "GRAPE_JDK_CANDIDATE must expand via TARGETARCH, not hard-code a "
        "single architecture")


def test_workspace_env_module_exports_jdk_symbols():
    sys_path = os.path.join(_ROOT, "src", "domains", "runtime", "engine",
                            "workspace_cache_env.py")
    src = _read(sys_path)
    for sym in ("JVM_ROOT", "detect_jdk_candidates", "inject_jdk_env",
                "GRAPE_JAVA_HOME_CANDIDATES"):
        assert sym in src, (
            f"workspace_cache_env.py lost JDK symbol {sym} -- session-side "
            f"JDK discovery broken (Issue #6568)")
