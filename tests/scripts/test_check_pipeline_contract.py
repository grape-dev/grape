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
