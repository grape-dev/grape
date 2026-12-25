"""Issue #7688：脚本级状态契约门禁的正反用例。"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "check_pipeline_contract.py"
spec = importlib.util.spec_from_file_location("check_pipeline_contract", _SCRIPT)
gate = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(gate)

_REL = "src/domains/runtime/a2a_dispatch.py"
_EP_REL = "src/domains/runtime/pipeline/event_pipeline.py"


def _errors(source, rel=_REL):
    tree = ast.parse(source)
    return gate._check_module_state_bag(_ROOT / rel, tree, rel)


def _stage_errors(source, rel=_EP_REL):
    tree = ast.parse(source)
    expected_arg, const_name = gate.STAGE_SIGNATURES[rel]
    real_tree = ast.parse((_ROOT / rel).read_text(encoding="utf-8"))
    names = tuple(gate._constant_stage_names(real_tree, const_name))
    return gate._check_stage_signatures(_ROOT / rel, tree, expected_arg, names)


def test_any_extra_kwarg_is_rejected():
    assert _errors("def f(**extra):\n    pass\n")


def test_locals_snapshot_is_rejected():
    assert _errors("def f():\n    return locals()\n")


def test_container_init_and_forwarders_are_allowed():
    assert not _errors(
        "class C:\n"
        "    def __init__(self, **fields):\n"
        "        pass\n"
        "def cursor(self, *a, **kw):\n"
        "    pass\n",
        _EP_REL,
    )


def test_stage_single_state_signature_passes():
    assert not _stage_errors("def _stage_admit(state):\n    pass\n")


def test_stage_with_extra_optional_param_is_rejected():
    assert _stage_errors("def _stage_admit(state, retry=False):\n    pass\n")


def test_stage_with_default_state_is_rejected():
    assert _stage_errors("def _stage_admit(state=None):\n    pass\n")


def test_stage_with_wrong_arg_name_is_rejected():
    assert _stage_errors("def _stage_admit(ctx):\n    pass\n")


def test_executor_segment_with_extra_param_is_rejected():
    assert _stage_errors(
        "def _run_once_env(ctx, extra=None):\n    pass\n",
        rel="src/domains/runtime/agents/executor.py",
    )


def test_stage_names_derive_from_module_constant():
    tree = ast.parse(
        "PIPELINE_STAGE_FUNCS = (_stage_a, _stage_b)\n"
        "def _stage_a(state):\n    pass\n"
    )
    assert gate._constant_stage_names(tree, "PIPELINE_STAGE_FUNCS") == [
        "_stage_a", "_stage_b"]


def test_stage_listed_in_constant_is_enforced():
    tree = ast.parse(
        "PIPELINE_STAGE_FUNCS = (_stage_new,)\n"
        "def _stage_new(state, retry=False):\n    pass\n"
    )
    expected_arg, const_name = gate.STAGE_SIGNATURES[_EP_REL]
    names = gate._constant_stage_names(tree, const_name)
    assert gate._check_stage_signatures(
        _ROOT / _EP_REL, tree, expected_arg, names)


_SPLIT_RULE = {
    "stages": ("X_STAGE_FUNCS",),
    "entries": ("entry_fn",),
    "arg": "state",
}


def _split_errors(source):
    tree = ast.parse(source)
    return gate._check_split_module(
        _ROOT / "src/domains/runtime/routes/webhook.py", tree, _SPLIT_RULE)


def test_split_stage_and_entry_within_limits_pass():
    assert not _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state):\n"
        "    return None\n"
        "def entry_fn():\n"
        "    return _stage_a\n"
    )


def test_split_stage_over_line_limit_is_rejected():
    body = "".join("    x = 1\n" for _ in range(151))
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state):\n" + body +
        "def entry_fn():\n    pass\n"
    )
    assert any("阶段函数" in e and "上限 150" in e for e in errors)


def test_split_entry_over_line_limit_is_rejected():
    body = "".join("    x = 1\n" for _ in range(81))
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state):\n    pass\n"
        "def entry_fn():\n" + body
    )
    assert any("入口函数" in e and "上限 80" in e for e in errors)


def test_split_stage_extra_optional_param_is_rejected():
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state, retry=False):\n    pass\n"
        "def entry_fn():\n    pass\n"
    )
    assert any("_stage_a" in e for e in errors)


def test_split_unregistered_helper_over_line_limit_is_rejected():
    body = "".join("    x = 1\n" for _ in range(151))
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state):\n    pass\n"
        "def unregistered_helper():\n" + body +
        "def entry_fn():\n    pass\n"
    )
    assert any("未登记辅助函数" in e and "unregistered_helper" in e for e in errors)


def test_split_stage_locals_snapshot_is_rejected():
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state):\n    return locals()\n"
        "def entry_fn():\n    pass\n"
    )
    assert any("locals()" in e for e in errors)


def test_split_stage_kwargs_is_rejected():
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state, **kw):\n"
        "    pass\n"
        "def entry_fn():\n"
        "    pass\n"
    )
    assert any("_stage_a" in e and "**kw" in e for e in errors)


def test_split_module_helper_kwargs_is_rejected():
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state):\n"
        "    pass\n"
        "def helper(state, **kw):\n"
        "    pass\n"
        "def entry_fn():\n"
        "    pass\n"
    )
    assert any("helper" in e and "**kw" in e for e in errors)


def test_split_module_helper_locals_snapshot_is_rejected():
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "def _stage_a(state):\n"
        "    pass\n"
        "def helper():\n"
        "    return locals()\n"
        "def entry_fn():\n"
        "    pass\n"
    )
    assert any("locals()" in e for e in errors)


def test_split_module_container_fields_init_is_allowed():
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "class State:\n"
        "    def __init__(self, **fields):\n"
        "        pass\n"
        "def _stage_a(state):\n"
        "    pass\n"
        "def entry_fn():\n"
        "    pass\n"
    )
    assert not errors


def test_split_module_container_bad_init_kwarg_is_rejected():
    errors = _split_errors(
        "X_STAGE_FUNCS = (_stage_a,)\n"
        "class State:\n"
        "    def __init__(self, **kwargs):\n"
        "        pass\n"
        "def _stage_a(state):\n"
        "    pass\n"
        "def entry_fn():\n"
        "    pass\n"
    )
    assert any("__init__" in e for e in errors)
