from __future__ import annotations

import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _run_without_pymysql(script: str) -> subprocess.CompletedProcess:
    code = textwrap.dedent(script).format(root=repr(str(_ROOT)))
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_pure_sqlite_runtime_imports_without_pymysql():
    result = _run_without_pymysql(
        """
        import importlib.abc
        import os
        import sys

        class _BlockPymysql(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "pymysql" or fullname.startswith("pymysql."):
                    raise ModuleNotFoundError("No module named 'pymysql'", name="pymysql")
                return None

        sys.meta_path.insert(0, _BlockPymysql())
        os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
        os.environ.pop("DEVOPS_DB_URL", None)
        sys.path.insert(0, {root})

        from src.kernel.mysql_compat import get_db_backend

        assert get_db_backend() == "sqlite"

        import src.kernel.featured_order

        assert "pymysql" not in sys.modules
        """
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_mysql_backend_without_pymysql_gives_install_hint():
    result = _run_without_pymysql(
        """
        import importlib.abc
        import os
        import sys

        class _BlockPymysql(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "pymysql" or fullname.startswith("pymysql."):
                    raise ModuleNotFoundError("No module named 'pymysql'", name="pymysql")
                return None

        sys.meta_path.insert(0, _BlockPymysql())
        os.environ["DEVOPS_DB_BACKEND"] = "mysql"
        sys.path.insert(0, {root})

        from src.kernel import mysql_compat

        messages = []
        calls = (
            lambda: mysql_compat._pymysql_connect(),
            lambda: mysql_compat.MySQLCompatDB().dedicated_connection(),
        )
        for call in calls:
            try:
                call()
            except ImportError as exc:
                messages.append(str(exc))
            else:
                raise AssertionError("expected ImportError when pymysql is missing")

        assert len(messages) == 2
        for message in messages:
            lowered = message.lower()
            assert "pymysql" in lowered, message
            assert "pip install" in lowered, message
        """
    )
    assert result.returncode == 0, result.stderr + result.stdout


def _requirement_specs(path: Path) -> list[str]:
    specs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        body = line.split("#", 1)[0].strip()
        if body:
            specs.append(body)
    return specs


def test_dependency_manifests_and_makefile_align():
    pyproject = _load_pyproject()
    project = pyproject["project"]
    core = [spec.lower() for spec in project["dependencies"]]
    otel = [spec.lower() for spec in project["optional-dependencies"]["otel"]]

    assert any(spec.startswith("openpyxl>=3.1") for spec in core)
    assert any(spec.startswith("httpx>=0.27") for spec in core)
    for spec in (
        "opentelemetry-sdk>=1.27,<2",
        "opentelemetry-exporter-otlp-proto-grpc>=1.27,<2",
        "opentelemetry-exporter-otlp-proto-http>=1.27,<2",
        "opentelemetry-instrumentation-fastapi>=0.48b0,<1",
        "opentelemetry-instrumentation-httpx>=0.48b0,<1",
    ):
        assert spec in otel

    local_specs = _requirement_specs(_ROOT / "requirements-local.txt")
    local_names = {re.split(r"[\[<>=!~; ]", spec, maxsplit=1)[0].lower() for spec in local_specs}
    assert not ({"pymysql", "dbutils", "lark-oapi"} & local_names)
    assert {"sqlalchemy", "openpyxl", "jsonschema", "click", "cubesandbox"} <= local_names

    req_specs = _requirement_specs(_ROOT / "requirements.txt")
    req_names = {
        re.split(r"[\[<>=!~; ]", spec, maxsplit=1)[0].lower().replace("_", "-") for spec in req_specs
    }
    core_names = {
        re.split(r"[\[<>=!~; ]", spec, maxsplit=1)[0].lower().replace("_", "-") for spec in project["dependencies"]
    }
    assert core_names <= req_names

    makefile = (_ROOT / "Makefile").read_text(encoding="utf-8")
    install_all = re.search(r"^install-all:.*$", makefile, re.M)
    assert install_all and "dev" not in install_all.group(0)
    assert "(mysql, obs, im)" in install_all.group(0)
    assert re.search(r"^\.PHONY:.*\binstall-all\b", makefile, re.M)
    assert re.search(r"^install-all:.*\n\t\$\(PYTHON\) -m pip install -e \"\.\[all\]\"", makefile, re.M)

    dockerfile = (_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY pyproject.toml" in dockerfile
    assert 'pip install --prefix=/install ".[mysql,obs,im]"' in dockerfile


def _load_pyproject() -> dict:
    tomllib = pytest.importorskip("tomllib")
    return tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))