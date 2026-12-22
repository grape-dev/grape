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
    expected_arg, names = gate.STAGE_SIGNATURES[rel]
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
