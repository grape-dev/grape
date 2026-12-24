import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import src.domains.runtime.routes.issues as I


def test_title_map_forwards_numbers(monkeypatch):
    seen = {}

    def _fake_group(repo_keys, numbers=None):
        seen["repo_keys"] = list(repo_keys)
        seen["numbers"] = numbers
        return {"gitcode:7": [{"title": "t7"}]}

    monkeypatch.setattr(I, "_group_events_by_issue", _fake_group)
    out = I._issue_title_map(["gitcode:o/r"], ["7"])
    assert seen["numbers"] == ["7"]
    assert out == {"7": "t7"}


def test_title_map_without_numbers_keeps_full_semantics(monkeypatch):
    seen = {}

    def _fake_group(repo_keys, numbers=None):
        seen["numbers"] = numbers
        return {}

    monkeypatch.setattr(I, "_group_events_by_issue", _fake_group)
    I._issue_title_map(["gitcode:o/r"])
    assert seen["numbers"] is None
