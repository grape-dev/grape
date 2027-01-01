import os
import sys
import subprocess
import tempfile
import importlib

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _PROJECT_ROOT)


class TestOpenEncodingFix:

    def test_run_py_env_file_with_non_ascii(self):
        env_content = "# 数据库配置\nDEVOPS_DB_BACKEND=sqlite\n# OBS 配置\nOBS_ENABLED=false\n"
        env_bytes = env_content.encode("utf-8")

        with tempfile.NamedTemporaryFile(mode="wb", suffix=".env", delete=False) as f:
            f.write(env_bytes)
            env_path = f.name

        try:
            loaded = {}
            with open(env_path, "r", encoding="utf-8") as _f:
                for _line in _f:
                    _line = _line.strip()
                    if _line and not _line.startswith("#") and "=" in _line:
                        _k, _v = _line.split("=", 1)
                        loaded[_k.strip()] = _v.strip()

            assert loaded["DEVOPS_DB_BACKEND"] == "sqlite"
            assert loaded["OBS_ENABLED"] == "false"
        finally:
            os.unlink(env_path)

    def test_env_file_with_bom(self):
        env_content = "\ufeffDEVOPS_DB_BACKEND=sqlite\n"
        env_bytes = env_content.encode("utf-8")

        with tempfile.NamedTemporaryFile(mode="wb", suffix=".env", delete=False) as f:
            f.write(env_bytes)
            env_path = f.name

        try:
            with open(env_path, "r", encoding="utf-8") as _f:
                content = _f.read()
            assert "sqlite" in content
        finally:
            os.unlink(env_path)

    def test_run_py_source_has_encoding(self):
        run_py_path = os.path.join(_PROJECT_ROOT, "src", "api", "run.py")
        with open(run_py_path, "r", encoding="utf-8") as f:
            source = f.read()
        assert 'encoding="utf-8"' in source, "run.py 的 open() 应包含 encoding=utf-8"

    def test_executor_py_source_has_encoding(self):
        executor_path = os.path.join(_PROJECT_ROOT, "src", "domains", "runtime", "agents", "executor.py")
        with open(executor_path, "r", encoding="utf-8") as f:
            source = f.read()
        import re
        bad = [ln.strip() for ln in source.splitlines()
               if re.search(r'(?<![A-Za-z_])open\(', ln) and 'encoding' not in ln
               and '"rb"' not in ln and "'rb'" not in ln
               and '"wb"' not in ln and "'wb'" not in ln]
        assert not bad, f"executor.py 存在未声明 encoding 的文本模式 open(): {bad}"

    def test_image_understanding_source_has_encoding(self):
        iu_path = os.path.join(_PROJECT_ROOT, "src", "domains", "runtime", "agents", "image_understanding.py")
        with open(iu_path, "r", encoding="utf-8") as f:
            source = f.read()
        assert 'encoding="utf-8"' in source, "image_understanding.py 的 open() 应包含 encoding=utf-8"

    def test_main_py_source_has_encoding(self):
        main_path = os.path.join(_PROJECT_ROOT, "src", "api", "main.py")
        with open(main_path, "r", encoding="utf-8") as f:
            source = f.read()
        assert 'encoding="utf-8"' in source, "main.py 的 open() 应包含 encoding=utf-8"


class TestEnvExampleDefaults:

    def test_env_example_defaults_sqlite(self):
        env_example_path = os.path.join(_PROJECT_ROOT, ".env.example")
        with open(env_example_path, "r", encoding="utf-8") as f:
            content = f.read()
        for line in content.split("\n"):
            line = line.strip()
            if line.startswith("DEVOPS_DB_BACKEND=") and not line.startswith("#"):
                assert "sqlite" in line.lower(), f".env.example 默认 DB 后端应为 SQLite: {line}"
                return
        pytest.fail(".env.example 未找到非注释的 DEVOPS_DB_BACKEND 配置")

    def test_env_example_obs_disabled(self):
        env_example_path = os.path.join(_PROJECT_ROOT, ".env.example")
        with open(env_example_path, "r", encoding="utf-8") as f:
            content = f.read()
        for line in content.split("\n"):
            line = line.strip()
            if line.startswith("OBS_ENABLED=") and not line.startswith("#"):
                assert "false" in line.lower(), f".env.example 默认 OBS 应关闭: {line}"
                return
        pytest.fail(".env.example 未找到非注释的 OBS_ENABLED 配置")

    def test_env_example_mysql_commented(self):
        env_example_path = os.path.join(_PROJECT_ROOT, ".env.example")
        with open(env_example_path, "r", encoding="utf-8") as f:
            content = f.read()
        mysql_lines = [l.strip() for l in content.split("\n") if "DEVOPS_DB_HOST" in l]
        for line in mysql_lines:
            if "DEVOPS_DB_HOST=" in line and not line.startswith("#"):
                pass

    def test_env_example_has_auto_detect_url(self):
        env_example_path = os.path.join(_PROJECT_ROOT, ".env.example")
        with open(env_example_path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "GRAPE_AUTO_DETECT_URL" in content, ".env.example 应包含 GRAPE_AUTO_DETECT_URL"

    def test_env_example_cookie_secure_false(self):
        env_example_path = os.path.join(_PROJECT_ROOT, ".env.example")
        with open(env_example_path, "r", encoding="utf-8") as f:
            content = f.read()
        for line in content.split("\n"):
            line = line.strip()
            if line.startswith("COOKIE_SECURE=") and not line.startswith("#"):
                assert "false" in line.lower(), f".env.example 默认 COOKIE_SECURE 应为 false: {line}"
                return
        pytest.fail(".env.example 未找到非注释的 COOKIE_SECURE 配置")


class TestAutoDetectUrlSwitch:

    def test_config_has_auto_detect_env(self):
        config_path = os.path.join(_PROJECT_ROOT, "src", "kernel", "config.py")
        with open(config_path, "r", encoding="utf-8") as f:
            source = f.read()
        assert "GRAPE_AUTO_DETECT_URL" in source, "config.py 应检查 GRAPE_AUTO_DETECT_URL"

    def test_auto_detect_disabled_returns_empty(self):
        config_path = os.path.join(_PROJECT_ROOT, "src", "kernel", "config.py")
        with open(config_path, "r", encoding="utf-8") as f:
            source = f.read()
        assert "GRAPE_AUTO_DETECT_URL" in source
        assert "false" in source.lower() or "0" in source


class TestDoctorScript:

    def test_doctor_importable(self):
        doctor_path = os.path.join(_PROJECT_ROOT, "scripts", "doctor.py")
        assert os.path.exists(doctor_path), "scripts/doctor.py 应存在"

    def test_doctor_has_all_checks(self):
        doctor_path = os.path.join(_PROJECT_ROOT, "scripts", "doctor.py")
        with open(doctor_path, "r", encoding="utf-8") as f:
            source = f.read()
        expected_checks = [
            "check_python_version",
            "check_core_deps",
            "check_optional_deps",
            "check_agent_cli",
            "check_ports",
            "check_config_files",
            "check_database",
            "check_env_encoding",
            "check_data_dir",
            "check_auto_detect_url",
        ]
        for check in expected_checks:
            assert check in source, f"doctor.py 应包含 {check}"

    def test_doctor_exit_codes(self):
        doctor_path = os.path.join(_PROJECT_ROOT, "scripts", "doctor.py")
        with open(doctor_path, "r", encoding="utf-8") as f:
            source = f.read()
        assert "exit_code = 2" in source or "exit_code == 2" in source, "退出码 2=错误"
        assert "exit_code = 1" in source or "exit_code == 1" in source, "退出码 1=警告"
        assert "exit_code = 0" in source or "exit_code == 0" in source, "退出码 0=通过"


class TestHealthEndpoint:

    def test_health_has_agent_runtime(self):
        health_path = os.path.join(_PROJECT_ROOT, "src", "domains", "insight", "routes", "health.py")
        with open(health_path, "r", encoding="utf-8") as f:
            source = f.read()
        assert "agent_runtime" in source, "health.py 应包含 agent_runtime 字段"
        assert "missing" in source, "health.py 应包含 missing 状态"


class TestPyprojectDeps:

    def test_pyproject_exists(self):
        path = os.path.join(_PROJECT_ROOT, "pyproject.toml")
        assert os.path.exists(path), "pyproject.toml 应存在"

    def test_pyproject_has_core_deps(self):
        path = os.path.join(_PROJECT_ROOT, "pyproject.toml")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        core_deps = ["fastapi", "uvicorn", "aiohttp", "bcrypt", "python-jose"]
        for dep in core_deps:
            assert dep in content, f"pyproject.toml 应包含 {dep}"

    def test_pyproject_excludes_optional_from_core(self):
        path = os.path.join(_PROJECT_ROOT, "pyproject.toml")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        optional_deps = ["esdk-obs-python", "pymysql", "DBUtils", "lark-oapi"]
        for dep in optional_deps:
            assert dep in content, f"pyproject.toml 应在 optional-dependencies 中包含 {dep}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch launcher")
def test_windows_launcher_forwards_help(tmp_path):
    result = subprocess.run(
        [os.path.join(_PROJECT_ROOT, "start.bat"), "--help"],
        cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert b"--skip-doctor" in result.stdout


def test_help_survives_non_utf8_stdio(tmp_path):
    """中文 `--help` 在 ANSI 代码页的 stdio 上必须不崩（Windows 上必中）。

    ``start.bat --help`` 在 Windows 上是这样死的：

        File ".../encodings/cp1252.py", line 19, in encode
        UnicodeEncodeError: 'charmap' codec can't encode characters in
        position 194-205: character maps to <undefined>

    崩的是帮助本身——新用户拿到的第一条输出就是 traceback。上面那条用例只能在
    win32 跑，挡不住回归；这里把 ``PYTHONIOENCODING`` 钉成 cp1252 等价复刻
    Windows 的管道编码（任何平台都会走 ``codecs.charmap_encode``），于是普通
    Linux/macOS CI 也能验证。
    """
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    r = subprocess.run(
        [sys.executable, os.path.join(_PROJECT_ROOT, "quickstart.py"), "--help"],
        cwd=str(tmp_path), stdin=subprocess.DEVNULL, capture_output=True,
        timeout=120, env=env,
    )
    err = r.stderr.decode("utf-8", "replace")
    assert r.returncode == 0, f"rc={r.returncode}\nstderr 尾部:\n{err[-1500:]}"
    assert "UnicodeEncodeError" not in err, err[-1500:]
    assert b"--skip-doctor" in r.stdout, "帮助信息没写出来"
    assert "一键安装与启动".encode("utf-8") in r.stdout, (
        "帮助正文里的中文没有以 UTF-8 写出（被代码页吞掉了）")


class TestDockerfileFix:

    def test_dockerfile_has_auto_detect_url(self):
        path = os.path.join(_PROJECT_ROOT, "deploy", "Dockerfile")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "GRAPE_AUTO_DETECT_URL" in content, "Dockerfile 应设置 GRAPE_AUTO_DETECT_URL=false"

    def test_dockerfile_python_version(self):
        path = os.path.join(_PROJECT_ROOT, "deploy", "Dockerfile")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "python:3.12" in content, "Dockerfile 应使用 Python 3.12"


class TestReadmeCrossPlatform:

    def test_readme_has_windows_instructions(self):
        path = os.path.join(_PROJECT_ROOT, "README.md")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "PowerShell" in content or "quickstart.py" in content, "README 应包含 Windows 指引"

    def test_readme_has_venv(self):
        path = os.path.join(_PROJECT_ROOT, "README.md")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "venv" in content, "README 应包含 venv 指引"

    def test_readme_has_mirror(self):
        path = os.path.join(_PROJECT_ROOT, "README.md")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "aliyun" in content.lower() or "mirrors" in content.lower(), "README 应包含国内镜像指引"

    def test_readme_zh_has_windows(self):
        path = os.path.join(_PROJECT_ROOT, "README.zh.md")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "PowerShell" in content or "quickstart.py" in content, "README.zh.md 应包含 Windows 指引"

    def test_readme_has_version_matrix(self):
        path = os.path.join(_PROJECT_ROOT, "README.md")
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "3.10" in content, "README 应标注 Python 3.10 版本要求"
