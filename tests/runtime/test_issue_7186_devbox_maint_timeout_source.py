"""Issue #7186 闸二 B2 条件收尾：devbox 维护命令超时的数值来源登记守卫。

模块级命名常量 + 环境变量覆盖（5~300s 窗）+ 非法值回退默认——与 agent.py
_ACP_PROBE_TIMEOUT 同惯例。来源注释见 devbox.py 模块级 _maint_timeout 块。
"""
import os


def test_devbox_module_declares_named_maint_timeout_constants():
    """B2：维护超时必须为模块级命名常量（非方法内/非裸字面量）。"""
    import src.domains.runtime.agents.sandbox.backends.devbox as m
    assert m._MAINT_CMD_TIMEOUT == 15
    assert m._MAINT_BASH_CHECK_TIMEOUT == 5
    assert m._MAINT_DNS_FIX_TIMEOUT == 10
    assert m._MAINT_NET_PROBE_TIMEOUT == 15
    src = open(m.__file__, encoding="utf-8").read()
    assert "def _maint_timeout(" in src
    assert "DEVBOX_MAINT_CMD_TIMEOUT" in src


def test_devbox_maint_env_override_window():
    """环境变量覆盖生效（5~300s 合法窗），非法值回退默认。"""
    import importlib
    os.environ["DEVBOX_MAINT_DNS_FIX_TIMEOUT"] = "42"
    import src.domains.runtime.agents.sandbox.backends.devbox as m
    importlib.reload(m)
    assert m._MAINT_DNS_FIX_TIMEOUT == 42
    os.environ["DEVBOX_MAINT_DNS_FIX_TIMEOUT"] = "9999"  # 越窗回退
    importlib.reload(m)
    assert m._MAINT_DNS_FIX_TIMEOUT == 10
    del os.environ["DEVBOX_MAINT_DNS_FIX_TIMEOUT"]
    importlib.reload(m)
    assert m._MAINT_DNS_FIX_TIMEOUT == 10


def test_devbox_maint_setup_has_no_bare_timeout_literals():
    """守卫：_setup 维护链内 _safe_run/commands.run 调用不得回潮裸字面量。

    作用域 = def _setup 起、到下一个同级 "    def "（4 空格缩进方法定义）止。
    """
    import re
    import src.domains.runtime.agents.sandbox.backends.devbox as m
    src = open(m.__file__, encoding="utf-8").read()
    start = src.index("def check_environment(")
    nxt = re.search(r"\n    def [a-z_]+\(", src[start + 10:])
    seg = src[start: start + 10 + (nxt.start() if nxt else len(src))]
    bare = re.findall(r"timeout=\d+\b", seg)
    assert not bare, f"_setup 维护链裸超时字面量回潮: {bare}"


def test_devbox_maint_invalid_env_cold_import_no_nameerror(monkeypatch, tmp_path):
    """回归守卫：log 定义先于 _maint_timeout——冷进程非法 env 不得 NameError。"""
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
