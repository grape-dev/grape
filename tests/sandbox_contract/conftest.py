from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture(scope="session")
def backend_modules():
    from scripts.sandbox_manifest_drift import iter_backend_modules
    return list(iter_backend_modules())


@pytest.fixture(scope="session")
def all_adapters(backend_modules):
    return [(m.ADAPTER, m.PROVIDER, m) for m in backend_modules]


@pytest.fixture(scope="session")
def cloud_adapters(all_adapters):
    return [(a, p, m) for a, p, m in all_adapters if getattr(a, "is_cloud", True)]
