"""Issue #4515：worker 默认并发按宿主机内存推导。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime.engine import concurrency  # noqa: E402
from src.domains.runtime.engine.concurrency import (  # noqa: E402
    MAX_CONCURRENT_CAP,
    derive_max_concurrent,
    host_mem_total_bytes,
    resolve_max_concurrent,
)

GIB = 1024 ** 3


class TestDerive:
    @pytest.mark.parametrize("total_gb, expected", [
        (1, 1),       # 小于一个槽也至少 1
        (7.4, 4),     # 7.4G 节点由 20 降到 4
        (8, 5),
        (16, 10),
        (32, MAX_CONCURRENT_CAP),
        (64, MAX_CONCURRENT_CAP),
    ])
    def test_by_total_memory(self, total_gb, expected):
        assert derive_max_concurrent(int(total_gb * GIB)) == expected

    def test_unknown_memory_uses_cap(self):
        assert derive_max_concurrent(None) == MAX_CONCURRENT_CAP
        assert derive_max_concurrent(0) == MAX_CONCURRENT_CAP


class TestResolve:
    def test_explicit_env_wins(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_MAX_CONCURRENT_TASKS", "3")
        assert resolve_max_concurrent() == 3

    def test_invalid_env_falls_back_to_derivation(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_MAX_CONCURRENT_TASKS", "abc")
        assert resolve_max_concurrent() == derive_max_concurrent(host_mem_total_bytes())

    def test_empty_env_falls_back_to_derivation(self, monkeypatch):
        monkeypatch.delenv("RUNTIME_MAX_CONCURRENT_TASKS", raising=False)
        monkeypatch.setattr(concurrency, "host_mem_total_bytes", lambda: 8 * GIB)
        assert resolve_max_concurrent("") == 5