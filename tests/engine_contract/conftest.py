import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry


def _all_acp_engines():
    from src.domains.runtime.engine.descriptor import get_registry
    return sorted(get_registry().all().keys())


def pytest_addoption(parser):
    parser.addoption("--engine", action="store", default=None,
                     help="只跑指定 canonical 引擎的契约用例")


def pytest_generate_tests(metafunc):
    if "engine" in metafunc.fixturenames:
        engines = _all_acp_engines()
        only = metafunc.config.getoption("--engine")
        if only:
            engines = [only]
        metafunc.parametrize("engine", engines)


@pytest.fixture()
def skip_engine_uninstalled(engine):
    from src.domains.runtime.engine.descriptor import get_registry
    d = get_registry().get(engine)
    if d is None:
        pytest.fail(f"unknown engine: {engine}")
    if d["protocol"] == "ghost":
        pytest.skip(f"ghost engine (known-probe only): {engine}")
    cli = d["discover"]["cli"]
    from src.domains.runtime.engine.os_adapter import find_cli
    if not find_cli(cli):
        pytest.skip(f"engine not installed: {cli} ({engine})")
    return d
