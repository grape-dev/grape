"""CS3-08: _ATTACH_LIST_CONCURRENCY env parsing and degraded-on-repo-failure.

- 0/negative concurrency clamps to 1 at usage site (no ThreadPoolExecutor crash).
- super-large concurrency clamps to len(page numbers) at usage site.
- repo-level exception sets degraded=True so the result is not cached.
"""
from __future__ import annotations

REPO = "gitcode:own/repo_cs308"


class _StubObs:
    def __init__(self, keys):
        self.keys = keys

    def list_objects_with_meta(self, prefix, cursor="", limit=1000):
        return [{"key": k, "size": 5} for k in self.keys if k.startswith(prefix)], None

    def temporary_url(self, key, expires=300):
        return f"https://obs.example/{key}?Expires={expires}"


class _CrashObs:
    def list_objects_with_meta(self, prefix, cursor="", limit=1000):
        raise RuntimeError("OBS repo-level failure")

    def temporary_url(self, key, expires=300):
        return f"https://obs.example/{key}"


def _keys(nums):
    return [f"issue_attachments/own/repo_cs308/{n}/f.md" for n in nums]


def test_zero_concurrency_clamps_to_one(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    fake = _StubObs(_keys(["1", "2"]))
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    monkeypatch.setattr(ri, "_ATTACH_LIST_CONCURRENCY", 0)
    ri._ATTACH_CACHE.clear()

    result, degraded = ri._issue_attachments_batch_uncached([REPO], numbers=["1", "2"])

    assert degraded is False
    assert sorted(result) == ["1", "2"]


def test_negative_concurrency_clamps_to_one(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    fake = _StubObs(_keys(["1", "2"]))
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    monkeypatch.setattr(ri, "_ATTACH_LIST_CONCURRENCY", -5)
    ri._ATTACH_CACHE.clear()

    result, degraded = ri._issue_attachments_batch_uncached([REPO], numbers=["1", "2"])

    assert degraded is False
    assert sorted(result) == ["1", "2"]


def test_huge_concurrency_clamps_to_page_size(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    fake = _StubObs(_keys(["1", "2", "3"]))
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    monkeypatch.setattr(ri, "_ATTACH_LIST_CONCURRENCY", 100000)
    ri._ATTACH_CACHE.clear()

    result, degraded = ri._issue_attachments_batch_uncached([REPO], numbers=["1", "2", "3"])

    assert degraded is False
    assert sorted(result) == ["1", "2", "3"]


def test_repo_level_exception_marks_degraded(monkeypatch, caplog):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    monkeypatch.setattr(storage_mod, "get_storage", lambda: _CrashObs())
    ri._ATTACH_CACHE.clear()

    with caplog.at_level("WARNING"):
        result, degraded = ri._issue_attachments_batch_uncached([REPO], numbers=["1", "2"])

    assert degraded is True
    assert result == {}
    assert any("repo-level" in r.message or "attachments batch failed" in r.message
               for r in caplog.records)


def test_repo_level_exception_result_not_cached(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    monkeypatch.setattr(storage_mod, "get_storage", lambda: _CrashObs())
    ri._ATTACH_CACHE.clear()

    out = ri._issue_attachments_batch([REPO], numbers=["1", "2"])

    assert out == {}
    assert ri._ATTACH_CACHE == {}


def test_module_level_zero_env_clamps_to_one(monkeypatch):
    import importlib

    import src.domains.runtime.routes.issues as ri

    monkeypatch.setenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", "0")
    importlib.reload(ri)
    try:
        assert ri._ATTACH_LIST_CONCURRENCY == 1
    finally:
        monkeypatch.delenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", raising=False)
        importlib.reload(ri)


def test_module_level_negative_env_clamps_to_one(monkeypatch):
    import importlib

    import src.domains.runtime.routes.issues as ri

    monkeypatch.setenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", "-3")
    importlib.reload(ri)
    try:
        assert ri._ATTACH_LIST_CONCURRENCY == 1
    finally:
        monkeypatch.delenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", raising=False)
        importlib.reload(ri)


def test_module_level_garbage_env_falls_back_to_default(monkeypatch):
    import importlib

    import src.domains.runtime.routes.issues as ri

    monkeypatch.setenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", "not-a-number")
    importlib.reload(ri)
    try:
        assert ri._ATTACH_LIST_CONCURRENCY == 8
    finally:
        monkeypatch.delenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", raising=False)
        importlib.reload(ri)


def test_module_level_inf_env_falls_back_to_default(monkeypatch):
    import importlib

    import src.domains.runtime.routes.issues as ri

    monkeypatch.setenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", "inf")
    importlib.reload(ri)
    try:
        assert ri._ATTACH_LIST_CONCURRENCY == 8
    finally:
        monkeypatch.delenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", raising=False)
        importlib.reload(ri)


def test_module_level_huge_float_env_falls_back_to_default(monkeypatch):
    import importlib

    import src.domains.runtime.routes.issues as ri

    monkeypatch.setenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", "1e400")
    importlib.reload(ri)
    try:
        assert ri._ATTACH_LIST_CONCURRENCY == 8
    finally:
        monkeypatch.delenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", raising=False)
        importlib.reload(ri)


def test_module_level_neg_inf_env_falls_back_to_default(monkeypatch):
    import importlib

    import src.domains.runtime.routes.issues as ri

    monkeypatch.setenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", "-inf")
    importlib.reload(ri)
    try:
        assert ri._ATTACH_LIST_CONCURRENCY == 8
    finally:
        monkeypatch.delenv("GRAPE_ISSUE_ATTACH_LIST_CONCURRENCY", raising=False)
        importlib.reload(ri)
