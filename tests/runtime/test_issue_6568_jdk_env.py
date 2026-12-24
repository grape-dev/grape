"""Issue #6568：worker 运行时 JDK 17 供给与 JAVA_HOME 切换。

覆盖：
- ``detect_jdk_candidates``：扫描 ``/usr/lib/jvm`` 目录名解析 JDK 主版本并升序返回；
- Maven 项目会话注入 ``GRAPE_JAVA_HOME_CANDIDATES``（17 优先、冒号分隔、
  ``GRAPE_JDK17_HOME`` 指向 17 的 JAVA_HOME）；
- 会话显式 ``JAVA_HOME`` 时不注入（选择权在会话，向后兼容）；
- 非 Maven 项目 / 无候选 / 空 workdir 零副作用；
- ``maybe_inject_maven_env`` 返回值暴露 jdk 字段供调用方记日志。
"""
import os

import pytest

from src.domains.runtime.engine import workspace_cache_env as wce


def _maven_project(tmp_path):
    work = tmp_path / "wt"
    work.mkdir()
    (work / "pom.xml").write_text("<project/>", encoding="utf-8")
    return work


def _fake_jvm_root(tmp_path, dirs):
    root = tmp_path / "jvm"
    root.mkdir()
    for name in dirs:
        (root / name).mkdir()
    return str(root)


@pytest.fixture
def jvm_11_and_17(tmp_path, monkeypatch):
    root = _fake_jvm_root(
        tmp_path, ["java-11-openjdk-amd64", "java-17-openjdk-amd64"])
    monkeypatch.setattr(wce, "JVM_ROOT", root)
    return root


class TestDetectJdkCandidates:
    def test_parses_versions_sorted_ascending(self, jvm_11_and_17):
        cands = wce.detect_jdk_candidates()
        assert cands == [(11, os.path.join(jvm_11_and_17,
                                           "java-11-openjdk-amd64")),
                         (17, os.path.join(jvm_11_and_17,
                                           "java-17-openjdk-amd64"))]

    def test_ignores_non_jdk_dirs_and_unparsable_names(self, tmp_path, monkeypatch):
        root = _fake_jvm_root(
            tmp_path, ["java-17-openjdk-amd64", "java-1.8.0-openjdk-amd64",
                       "junk", "notjava"])
        monkeypatch.setattr(wce, "JVM_ROOT", root)
        assert wce.detect_jdk_candidates() == [
            (17, os.path.join(root, "java-17-openjdk-amd64"))]

    def test_missing_root_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(wce, "JVM_ROOT", str(tmp_path / "absent"))
        assert wce.detect_jdk_candidates() == []


class TestInjectJdkEnv:
    def test_maven_project_gets_candidates_17_first(self, jvm_11_and_17, tmp_path):
        work = _maven_project(tmp_path)
        env = {}
        out = wce.inject_jdk_env(env, str(work))
        assert out["applicable"] is True
        assert out["jdk17_home"] == os.path.join(jvm_11_and_17,
                                                 "java-17-openjdk-amd64")
        assert env["GRAPE_JAVA_HOME_CANDIDATES"] == os.pathsep.join([
            os.path.join(jvm_11_and_17, "java-17-openjdk-amd64"),
            os.path.join(jvm_11_and_17, "java-11-openjdk-amd64")])
        assert env["GRAPE_JDK17_HOME"] == os.path.join(
            jvm_11_and_17, "java-17-openjdk-amd64")

    def test_explicit_java_home_wins(self, jvm_11_and_17, tmp_path):
        work = _maven_project(tmp_path)
        env = {"JAVA_HOME": "/opt/custom-jdk"}
        out = wce.inject_jdk_env(env, str(work))
        # 会话显式选择优先：不注入候选键，不改写 JAVA_HOME
        assert out["applicable"] is True
        assert out["respected_java_home"] == "/opt/custom-jdk"
        assert "GRAPE_JAVA_HOME_CANDIDATES" not in env
        assert env["JAVA_HOME"] == "/opt/custom-jdk"

    def test_non_maven_project_noop(self, jvm_11_and_17, tmp_path):
        work = tmp_path / "plain"
        work.mkdir()
        env = {}
        out = wce.inject_jdk_env(env, str(work))
        assert out["applicable"] is False
        assert env == {}

    def test_no_candidates_noop(self, tmp_path, monkeypatch):
        monkeypatch.setattr(wce, "JVM_ROOT", str(tmp_path / "absent"))
        work = _maven_project(tmp_path)
        env = {}
        out = wce.inject_jdk_env(env, str(work))
        assert out["applicable"] is True
        assert out["jdk17_home"] == ""
        assert "GRAPE_JAVA_HOME_CANDIDATES" not in env

    def test_empty_workdir_noop(self, jvm_11_and_17):
        env = {}
        out = wce.inject_jdk_env(env, "")
        assert out["applicable"] is False
        assert env == {}


class TestMaybeInjectIntegration:
    def test_maven_project_returns_jdk_fields(self, jvm_11_and_17, tmp_path):
        work = _maven_project(tmp_path)
        env = {}
        out = wce.maybe_inject_maven_env(env, str(work))
        assert out["applicable"] is True
        assert out["jdk17_home"] == os.path.join(
            jvm_11_and_17, "java-17-openjdk-amd64")
        assert out["jdk_candidates"]
        assert env["GRAPE_JAVA_HOME_CANDIDATES"]

    def test_non_maven_project_has_no_jdk_fields(self, jvm_11_and_17, tmp_path):
        work = tmp_path / "plain"
        work.mkdir()
        env = {}
        out = wce.maybe_inject_maven_env(env, str(work))
        assert out["applicable"] is False
        assert "GRAPE_JAVA_HOME_CANDIDATES" not in env
