"""Issue #6090：codearts data-dir-overridden 计数器分层化（kernel 指标契约）。

缺陷：`src/domains/runtime/engine/codearts.py` 顶层 `from prometheus_client import Counter`
+ `from src.domains.insight import public`。worker 包按设计不装 prometheus_client，
于是每次启动刷一条 ``codearts data-dir-overridden counter unavailable:
ModuleNotFoundError: No module named 'prometheus_client'``；降级分支还用
``pragma: no cover`` 规避，单测覆盖不到。

修复：计数器下沉 `src/kernel/codearts_metrics.py`（可安装收集器 + record 入口，
未安装即 no-op），由 `src/domains/insight/observability/__init__.py` 启动期
`install(registry)`；业务侧只调 `record_overridden()`。

本文件锁定七件事：
1. 指标名与 #5370 一致（看板/告警不断档）：`grape_codearts_data_dir_overridden_total`；
2. 主控侧：install 注册成功、命中 +1、同 registry 幂等、多 registry 同步计数；
3. worker 侧：无 prometheus_client 时 `install()` 返回 False、record no-op 不抛；
4. worker 侧：`codearts` 模块在无 prometheus_client 下 import 不打 "counter unavailable"
   WARNING（本单诉求本体）；
5. 接线：`note_wrapper_overridden()` 命中即 kernel 计数 +1（且非命中不计数）；
6. 源级守卫：`codearts.py` 不再依赖 prometheus/insight（AST import 检查），
   `observability` 确实注册；
7. kernel 模块自身「顶层零硬依赖」：顶层不 import prometheus_client，无依赖重导入不报。
"""
import ast
import importlib
import sys

import pytest

from src.kernel import codearts_metrics as CM

_CODEARTS_MOD = "src.domains.runtime.engine.codearts"


def _imported_modules(src: str) -> set:
    """收集源码中所有 import 引用的模块名（含函数内惰性 import）。"""
    tree = ast.parse(src)
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    return mods


def _module_level_source(src: str) -> str:
    """只保留模块顶层语句（跳过函数/类体与 docstring），用于窄口径字符断言。"""
    tree = ast.parse(src)
    lines = src.splitlines()
    chunks = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        value = getattr(node, "value", None)
        if isinstance(node, ast.Expr) and isinstance(value, ast.Constant) \
                and isinstance(value.value, str):
            continue
        end = getattr(node, "end_lineno", node.lineno)
        chunks.append("\n".join(lines[node.lineno - 1:end]))
    return "\n".join(chunks)


@pytest.fixture
def isolated_installs():
    """隔离 kernel 全局 `_INSTALLS`：用例自己注册的 registry 不吃别的用例的账。"""
    snapshot = list(CM._INSTALLS)
    CM.reset_installs()
    try:
        yield
    finally:
        CM._INSTALLS[:] = snapshot


def _sample(reg) -> float:
    return reg.get_sample_value(CM.OVERRIDDEN_TOTAL_METRIC) or 0.0


# =====================================================================
# 1. 指标名契约
# =====================================================================

def test_metric_name_matches_issue_5370_dashboard():
    """看板/告警按 #5370 的指标名检索——本单只改依赖路径，不改名。"""
    assert CM.OVERRIDDEN_TOTAL_METRIC == "grape_codearts_data_dir_overridden_total"
    assert not CM.OVERRIDDEN_TOTAL_METRIC.startswith("_")


# =====================================================================
# 2. 主控侧：注册 + 计数
# =====================================================================

def test_install_registers_metric_and_record_bumps(isolated_installs):
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    assert CM.install(reg) is True
    assert _sample(reg) == 0.0, "注册后应能以 0 暴露（命中前即存在序列）"

    CM.record_overridden()
    CM.record_overridden()
    assert _sample(reg) == 2.0, "每次命中无条件 wrapper 记 1（#5370 语义）"


def test_install_is_idempotent_per_registry(isolated_installs):
    """同 registry 二次 install 返回 False 且不重复建收集器（不会双计数）。"""
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    assert CM.install(reg) is True
    assert CM.install(reg) is False

    CM.record_overridden()
    assert _sample(reg) == 1.0, "重复 install 不得产生第二个收集器导致双计数"


def test_record_counts_all_installed_registries(isolated_installs):
    """各测试各建 registry：record 对所有已注册 registry 同步计数。"""
    from prometheus_client import CollectorRegistry

    reg_a, reg_b = CollectorRegistry(), CollectorRegistry()
    assert CM.install(reg_a) is True
    assert CM.install(reg_b) is True

    CM.record_overridden()
    assert _sample(reg_a) == 1.0
    assert _sample(reg_b) == 1.0


def test_record_is_noop_before_install(isolated_installs):
    """未安装（worker 进程不暴露 /metrics）时 record 必须 no-op 且不抛。"""
    CM.record_overridden()          # 不抛即通过
    CM.record_overridden()


# =====================================================================
# 3. worker 侧：无 prometheus_client 降级
# =====================================================================

def test_install_degrades_to_noop_without_prometheus_client(monkeypatch, isolated_installs):
    from prometheus_client import CollectorRegistry

    monkeypatch.setitem(sys.modules, "prometheus_client", None)   # import → ImportError
    assert CM.install(CollectorRegistry()) is False
    assert CM._INSTALLS == [], "依赖缺失不得落半成品收集器"
    CM.record_overridden()                                        # 仍是 no-op，不抛


def test_kernel_metrics_has_no_top_level_prometheus_hard_import():
    """kernel 模块自身「顶层零硬依赖」承诺需有守卫（PR #3055 QA O1）。

    若日后在 ``src/kernel/codearts_metrics.py`` 顶层加 ``from prometheus_client
    import ...``，worker 侧 WARNING 会回归；本用例在源码层面直接变红。
    """
    import inspect

    src = inspect.getsource(CM)
    tree = ast.parse(src)
    top_imports = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            top_imports.add(node.module or "")
    assert not any(m == "prometheus_client" or m.startswith("prometheus_client.")
                   for m in top_imports), (
        "kernel codearts_metrics 顶层不得 import prometheus_client"
        f"（worker 包不带该依赖，#6090）：{sorted(top_imports)}")


def test_kernel_metrics_reimport_without_prometheus_client_is_clean(monkeypatch, caplog):
    """pop 后重导入：顶层加了硬依赖时，本用例在无 prometheus_client 下必红（QA O1）。"""
    caplog.set_level("DEBUG")
    original = sys.modules.get("src.kernel.codearts_metrics")
    importlib.import_module("src.kernel.codearts_metrics")
    monkeypatch.setitem(sys.modules, "prometheus_client", None)
    try:
        sys.modules.pop("src.kernel.codearts_metrics", None)
        module = importlib.import_module("src.kernel.codearts_metrics")
        assert module is not None
        assert module.install(object()) is False
    finally:
        sys.modules.pop("src.kernel.codearts_metrics", None)
        if original is not None:
            sys.modules["src.kernel.codearts_metrics"] = original
    assert "prometheus_client" not in caplog.text


def test_codearts_import_without_prometheus_client_has_no_warning(monkeypatch, caplog):
    """本单诉求本体：worker 环境 import codearts 不得再刷 counter unavailable WARNING。"""
    caplog.set_level("DEBUG")
    original = sys.modules.get(_CODEARTS_MOD)
    importlib.import_module(_CODEARTS_MOD)                        # 确保已在 sys.modules

    monkeypatch.setitem(sys.modules, "prometheus_client", None)
    try:
        sys.modules.pop(_CODEARTS_MOD, None)
        module = importlib.import_module(_CODEARTS_MOD)           # 无依赖也必须能 import
        assert module is not None
    finally:
        sys.modules.pop(_CODEARTS_MOD, None)
        if original is not None:
            sys.modules[_CODEARTS_MOD] = original

    assert "counter unavailable" not in caplog.text, (
        "worker 最小依赖下不得再打印 counter unavailable WARNING："
        + caplog.text
    )
    assert "prometheus_client" not in caplog.text


# =====================================================================
# 4. 接线：note_wrapper_overridden → kernel record
# =====================================================================

def test_note_wrapper_overridden_bumps_kernel_counter(isolated_installs):
    from prometheus_client import CollectorRegistry

    from src.domains.runtime.engine import codearts as rc

    reg = CollectorRegistry()
    assert CM.install(reg) is True

    probe = {"path": "/opt/codearts/installers/codearts",
             "status": rc.WRAPPER_STATE_OVERRIDDEN,
             "line": 'export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"'}
    assert rc.note_wrapper_overridden(probe) == "codearts_data_dir_overridden"
    assert _sample(reg) == 1.0

    CM.record_overridden()
    assert _sample(reg) == 2.0

    # 未命中（default / no-line / missing）不计数，也不返回原因码
    assert rc.note_wrapper_overridden({"status": rc.WRAPPER_STATE_DEFAULT}) == ""
    assert rc.note_wrapper_overridden({}) == ""
    assert _sample(reg) == 2.0


def test_note_wrapper_overridden_does_not_raise_without_install(isolated_installs):
    """worker 侧（未安装指标）命中路径仍返回原因码，且不因缺指标抛异常。"""
    from src.domains.runtime.engine import codearts as rc

    probe = {"path": "/x/wrapper", "status": rc.WRAPPER_STATE_OVERRIDDEN,
             "line": 'export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"'}
    assert rc.note_wrapper_overridden(probe) == "codearts_data_dir_overridden"


# =====================================================================
# 5. 源级守卫：分层契约不被回退
# =====================================================================

def test_codearts_source_has_no_prometheus_or_insight_import():
    """源级守卫：codearts.py 任何层级都不得再 import prometheus_client / insight 域。

    PR #3055 QA O2：改用 AST import 检查（原整文件子串断言会把未来其它位置
    合法的 ``pragma: no cover`` 误红，且报错误导指向 #6090）；字符类断言只扫
    模块顶层语句窗口（跳过函数/类体与 docstring）。
    """
    import inspect

    from src.domains.runtime.engine import codearts as rc

    src = inspect.getsource(rc)
    mods = _imported_modules(src)
    offenders = sorted(
        m for m in mods
        if m == "prometheus_client" or m.startswith("prometheus_client.")
        or m == "src.domains.insight" or m.startswith("src.domains.insight."))
    assert not offenders, (
        "codearts.py 不得 import prometheus_client / insight 域（含函数内惰性 "
        f"import，注册职责归 observability）：{offenders}（#6090）")
    assert "src.kernel.codearts_metrics" in mods, (
        "计数必须走 kernel codearts_metrics.record_overridden 入口（#6090）")

    top = _module_level_source(src)
    assert "counter unavailable" not in top, (
        "模块顶层降级不得再打 counter unavailable WARNING（#6090）")
    assert "prometheus_registry(" not in top, (
        "模块顶层不得自取 insight registry（#6090）")
    assert "pragma: no cover" not in top, (
        "模块顶层降级路径必须可测，不再用 pragma 规避（#6090）")


def test_observability_registers_codearts_metric():
    """主控启动路径必须把该指标注册进 insight 的 registry（/metrics 才能暴露）。"""
    import inspect

    from src.domains.insight import observability as obs

    src = inspect.getsource(obs)
    assert "_install_codearts_metrics(registry)" in src, (
        "observability 启动期必须 install codearts 指标（#6090）")
    assert obs.registry.get_sample_value(CM.OVERRIDDEN_TOTAL_METRIC) is not None, (
        "insight registry 应已注册 grape_codearts_data_dir_overridden_total")