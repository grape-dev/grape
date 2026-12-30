"""CS3-01: per-issue attachment enumeration failure must not be silently swallowed.

When one issue's OBS prefix list raises, the batch function must:
- log a warning with the issue number (no sensitive content);
- return degraded=True so the caching layer skips writing;
- keep successful issues' results intact.
When all issues succeed, degraded=False and the result is cached normally.
"""
from __future__ import annotations

import pytest

REPO = "gitcode:own/repo_cs301"


class _FlakyObs:
    def __init__(self, keys, fail_prefixes=None):
        self.keys = keys
        self.fail_prefixes = set(fail_prefixes or [])
        self.prefixes = []

    def list_objects_with_meta(self, prefix, cursor="", limit=1000):
        self.prefixes.append(prefix)
        if prefix in self.fail_prefixes:
            raise RuntimeError("OBS transient failure")
        return [{"key": k, "size": 5} for k in self.keys if k.startswith(prefix)], None

    def temporary_url(self, key, expires=300):
        return f"https://obs.example/{key}?Expires={expires}"


def test_partial_enumeration_failure_logs_and_marks_degraded(monkeypatch, caplog):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    keys_ok = [f"issue_attachments/own/repo_cs301/1/a.md"]
    keys_fail = [f"issue_attachments/own/repo_cs301/2/b.md"]
    all_keys = keys_ok + keys_fail
    fail_prefix = "issue_attachments/own/repo_cs301/2/"
    fake = _FlakyObs(all_keys, fail_prefixes=[fail_prefix])
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()

    with caplog.at_level("WARNING"):
        result, degraded = ri._issue_attachments_batch_uncached([REPO], numbers=["1", "2"])

    assert degraded is True
    assert "1" in result
    assert [it["filename"] for it in result["1"]] == ["a.md"]
    assert "2" not in result
    assert any("issue #2" in r.message for r in caplog.records)


def test_all_succeed_returns_not_degraded(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    keys = [f"issue_attachments/own/repo_cs301/{n}/f.md" for n in ("1", "2")]
    fake = _FlakyObs(keys)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()

    result, degraded = ri._issue_attachments_batch_uncached([REPO], numbers=["1", "2"])

    assert degraded is False
    assert sorted(result) == ["1", "2"]


def test_degraded_result_not_cached(monkeypatch, caplog):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    keys_ok = [f"issue_attachments/own/repo_cs301/1/a.md"]
    keys_fail = [f"issue_attachments/own/repo_cs301/2/b.md"]
    all_keys = keys_ok + keys_fail
    fail_prefix = "issue_attachments/own/repo_cs301/2/"
    fake = _FlakyObs(all_keys, fail_prefixes=[fail_prefix])
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()

    with caplog.at_level("WARNING"):
        out = ri._issue_attachments_batch([REPO], numbers=["1", "2"])

    assert "1" in out
    assert [it["filename"] for it in out["1"]] == ["a.md"]
    assert ri._ATTACH_CACHE == {}


def test_all_succeed_cached(monkeypatch):
    import src.domains.runtime.routes.issues as ri
    import src.domains.runtime.storage as storage_mod

    keys = [f"issue_attachments/own/repo_cs301/{n}/f.md" for n in ("1", "2")]
    fake = _FlakyObs(keys)
    monkeypatch.setattr(storage_mod, "get_storage", lambda: fake)
    ri._ATTACH_CACHE.clear()

    out = ri._issue_attachments_batch([REPO], numbers=["1", "2"])
    assert sorted(out) == ["1", "2"]
    assert len(ri._ATTACH_CACHE) == 1
