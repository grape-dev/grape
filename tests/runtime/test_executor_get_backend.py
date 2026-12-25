import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry
from src.domains.runtime.agents import executor


def test_get_backend_unknown_name_raises_with_registry_list():
    with pytest.raises(KeyError) as ei:
        executor.get_backend("no-such-engine")
    msg = str(ei.value)
    assert "no-such-engine" in msg
    for registered in ("opencode", "hermes", "hwcloud", "aishell-dsh"):
        assert registered in msg


def test_get_backend_registered_name_returns_backend():
    b = executor.get_backend("hermes")
    assert b is executor._BACKENDS["hermes"]


def test_get_backend_or_none_keeps_none_semantics():
    assert executor.get_backend_or_none("no-such-engine") is None
    assert executor.get_backend_or_none("") is None
    assert executor.get_backend_or_none(None) is None
    assert executor.get_backend_or_none("hermes") is not None


def test_no_silent_opencode_fallback():
    with pytest.raises(KeyError):
        executor.get_backend("hermess")
