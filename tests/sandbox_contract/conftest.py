"""沙箱平台解耦契约测试套（Issue #5124 桶1）。

L0 层：纯文件/纯内存，CI 恒跑、零环境依赖、恒不许 skip。
覆盖 MANIFEST 必填字段/值域校验（test_L0_manifest.py）与判定形态防回潮
（test_L0_no_scatter.py）。

对象集按 pkgutil 自动发现 backends/*.py 的 ADAPTER+PROVIDER，直接遍历模块而非
``_build_registries()``——后者按 GRAPESANDBOX_DISABLED_PLATFORMS 过滤 devbox，
会让「下架平台的 MANIFEST」逃过守卫。
"""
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
