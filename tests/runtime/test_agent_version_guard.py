import subprocess, sys, os


def test_agent_module_has_version_guard():
    p = os.path.join(os.path.dirname(__file__), "..", "..", "src", "domains", "runtime", "engine", "agent.py")
    src = open(p, encoding="utf-8").read()
    guard_idx = src.find("requires Python >= 3.10")
    first_import = src.find("import asyncio, json")
    assert guard_idx != -1, "agent.py 应含版本守卫"
    assert guard_idx < first_import, "版本守卫应在 import 之前（防 import 期崩溃）"


def test_agent_imports_on_current_python():
    import importlib
    m = importlib.import_module("src.domains.runtime.engine.agent")
    assert hasattr(m, "main")


def test_main_requires_token():
    import importlib
    from unittest.mock import patch
    import tempfile
    m = importlib.import_module("src.domains.runtime.engine.agent")
    old_env = os.environ.get("RUNTIME_TOKEN")
    os.environ.pop("RUNTIME_TOKEN", None)
    with tempfile.TemporaryDirectory() as tmp_dir:
        _fake_pid = os.path.join(tmp_dir, "worker.pid")
        try:
            with patch("src.domains.runtime.engine.os_adapter.kill_existing_worker", return_value=False), \
                 patch("src.domains.runtime.engine.os_adapter.pid_file", return_value=_fake_pid):
                with __import__("contextlib").redirect_stderr(__import__("io").StringIO()) as err:
                    m.main()
        except SystemExit as e:
            assert e.code == 1
        finally:
            if old_env is not None:
                os.environ["RUNTIME_TOKEN"] = old_env
