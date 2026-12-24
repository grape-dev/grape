import ast
import importlib
import sys

import pytest

from src.kernel import codearts_metrics as CM

_CODEARTS_MOD = "src.domains.runtime.engine.codearts"


def _imported_modules(src: str) -> set:
    tree = ast.parse(src)
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(node.module or "")
    return mods


def _module_level_source(src: str) -> str:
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
    snapshot = list(CM._INSTALLS)
    CM.reset_installs()
    try:
        yield
    finally:
        CM._INSTALLS[:] = snapshot


def _sample(reg) -> float:
    return reg.get_sample_value(CM.OVERRIDDEN_TOTAL_METRIC) or 0.0



def test_metric_name_matches_issue_5370_dashboard():
    assert CM.OVERRIDDEN_TOTAL_METRIC == "grape_codearts_data_dir_overridden_total"
    assert not CM.OVERRIDDEN_TOTAL_METRIC.startswith("_")



def test_install_registers_metric_and_record_bumps(isolated_installs):
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    assert CM.install(reg) is True
    assert _sample(reg) == 0.0, "注册后应能以 0 暴露（命中前即存在序列）"

    CM.record_overridden()
    CM.record_overridden()
    assert _sample(reg) == 2.0, "每次命中无条件 wrapper 记 1（#5370 语义）"


def test_install_is_idempotent_per_registry(isolated_installs):
    from prometheus_client import CollectorRegistry

    reg = CollectorRegistry()
    assert CM.install(reg) is True
    assert CM.install(reg) is False

    CM.record_overridden()
    assert _sample(reg) == 1.0, "重复 install 不得产生第二个收集器导致双计数"


def test_record_counts_all_installed_registries(isolated_installs):
    from prometheus_client import CollectorRegistry

    reg_a, reg_b = CollectorRegistry(), CollectorRegistry()
    assert CM.install(reg_a) is True
    assert CM.install(reg_b) is True

    CM.record_overridden()
    assert _sample(reg_a) == 1.0
    assert _sample(reg_b) == 1.0


def test_record_is_noop_before_install(isolated_installs):
    CM.record_overridden()
    CM.record_overridden()



def test_install_degrades_to_noop_without_prometheus_client(monkeypatch, isolated_installs):
    from prometheus_client import CollectorRegistry

    monkeypatch.setitem(sys.modules, "prometheus_client", None)
    assert CM.install(CollectorRegistry()) is False
    assert CM._INSTALLS == [], "依赖缺失不得落半成品收集器"
    CM.record_overridden()


def test_kernel_metrics_has_no_top_level_prometheus_hard_import():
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
    caplog.set_level("DEBUG")
    original = sys.modules.get(_CODEARTS_MOD)
    importlib.import_module(_CODEARTS_MOD)

    monkeypatch.setitem(sys.modules, "prometheus_client", None)
    try:
        sys.modules.pop(_CODEARTS_MOD, None)
        module = importlib.import_module(_CODEARTS_MOD)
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

    assert rc.note_wrapper_overridden({"status": rc.WRAPPER_STATE_DEFAULT}) == ""
    assert rc.note_wrapper_overridden({}) == ""
    assert _sample(reg) == 2.0


def test_note_wrapper_overridden_does_not_raise_without_install(isolated_installs):
    from src.domains.runtime.engine import codearts as rc

    probe = {"path": "/x/wrapper", "status": rc.WRAPPER_STATE_OVERRIDDEN,
             "line": 'export KERNEL_DATA_DIR="$HOME/.codeartsdoer/cli-data"'}
    assert rc.note_wrapper_overridden(probe) == "codearts_data_dir_overridden"



def test_codearts_source_has_no_prometheus_or_insight_import():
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
    import inspect

    from src.domains.insight import observability as obs

    src = inspect.getsource(obs)
    assert "_install_codearts_metrics(registry)" in src, (
        "observability 启动期必须 install codearts 指标（#6090）")
    assert obs.registry.get_sample_value(CM.OVERRIDDEN_TOTAL_METRIC) is not None, (
        "insight registry 应已注册 grape_codearts_data_dir_overridden_total")
