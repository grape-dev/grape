import os


def test_devbox_module_declares_named_maint_timeout_constants():
    import src.domains.runtime.agents.sandbox.backends.devbox as m
    assert m._MAINT_CMD_TIMEOUT == 15
    assert m._MAINT_BASH_CHECK_TIMEOUT == 5
    assert m._MAINT_DNS_FIX_TIMEOUT == 10
    assert m._MAINT_NET_PROBE_TIMEOUT == 15
    src = open(m.__file__, encoding="utf-8").read()
    assert "def _maint_timeout(" in src
    assert "DEVBOX_MAINT_CMD_TIMEOUT" in src


def test_devbox_maint_env_override_window():
    import importlib
    os.environ["DEVBOX_MAINT_DNS_FIX_TIMEOUT"] = "42"
    import src.domains.runtime.agents.sandbox.backends.devbox as m
    importlib.reload(m)
    assert m._MAINT_DNS_FIX_TIMEOUT == 42
    os.environ["DEVBOX_MAINT_DNS_FIX_TIMEOUT"] = "9999"
    importlib.reload(m)
    assert m._MAINT_DNS_FIX_TIMEOUT == 10
    del os.environ["DEVBOX_MAINT_DNS_FIX_TIMEOUT"]
    importlib.reload(m)
    assert m._MAINT_DNS_FIX_TIMEOUT == 10


def test_devbox_maint_setup_has_no_bare_timeout_literals():
    import re
    import src.domains.runtime.agents.sandbox.backends.devbox as m
    src = open(m.__file__, encoding="utf-8").read()
    start = src.index("def check_environment(")
    nxt = re.search(r"\n    def [a-z_]+\(", src[start + 10:])
    seg = src[start: start + 10 + (nxt.start() if nxt else len(src))]
    bare = re.findall(r"timeout=\d+\b", seg)
    assert not bare, f"_setup 维护链裸超时字面量回潮: {bare}"


def test_devbox_maint_invalid_env_cold_import_no_nameerror(monkeypatch, tmp_path):
    import subprocess, sys
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("DEVBOX_MAINT_")}
    env["DEVBOX_MAINT_DNS_FIX_TIMEOUT"] = "not-a-number"
    import pathlib
    repo_root = pathlib.Path(m_file).parents[5] if False else None
    import src.domains.runtime.agents.sandbox.backends.devbox as m
    repo_root = pathlib.Path(m.__file__).resolve().parents[6]
    code = ("import src.domains.runtime.agents.sandbox.backends.devbox as m; "
            "assert m._MAINT_DNS_FIX_TIMEOUT == 10; print('ok')")
    env["PYTHONPATH"] = str(repo_root)
    r = subprocess.run([sys.executable, "-c", code], env=env,
                       cwd=str(repo_root), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, f"cold import failed: {r.stderr[-400:]}"
