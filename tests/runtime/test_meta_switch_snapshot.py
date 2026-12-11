# -*- coding: utf-8 -*-
"""开关现状快照必须与开关自身生效判据一致（A14 语义反转回归）。

自动收口默认关、sre 豁免默认开；未配置/仅场景级/仓库级覆盖三态下，
`snapshot().effective_enabled` 与各自 is_enabled 的结论必须同值。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime import issue_closed_autoclose as ac  # noqa: E402
from src.domains.runtime import meta_switch  # noqa: E402
from src.domains.runtime import sre_merge_exempt as se  # noqa: E402


@pytest.fixture()
def store(monkeypatch):
    data = {}
    monkeypatch.setattr(meta_switch, "_read", lambda key: data.get(key, ""))
    monkeypatch.setattr(meta_switch, "_write",
                        lambda key, value: data.__setitem__(key, value))
    return data


def test_unconfigured_matches_each_gate(store):
    ac_snap = meta_switch.snapshot(ac._SWITCH_PREFIX, "gitcode:o/r", "", default=False)
    assert ac_snap["effective_enabled"] is False
    assert ac_snap["effective_enabled"] is ac.is_enabled("gitcode:o/r", "")

    se_snap = meta_switch.snapshot(se.SWITCH_PREFIX, "gitcode:o/r", "", default=True)
    assert se_snap["effective_enabled"] is True
    assert se_snap["effective_enabled"] is se.is_enabled("gitcode:o/r", "")


def test_scene_only_and_repo_override_match_each_gate(store):
    meta_switch.set_scene(ac._SWITCH_PREFIX, "scene-1", True)
    ac_snap = meta_switch.snapshot(ac._SWITCH_PREFIX, "gitcode:o/r", "scene-1", default=False)
    assert ac_snap["effective_enabled"] is ac.is_enabled("gitcode:o/r", "scene-1") is True

    meta_switch.set_repo(ac._SWITCH_PREFIX, "gitcode:o/r", False)
    ac_snap = meta_switch.snapshot(ac._SWITCH_PREFIX, "gitcode:o/r", "scene-1", default=False)
    assert ac_snap["effective_enabled"] is ac.is_enabled("gitcode:o/r", "scene-1") is False
    assert ac_snap["repo_enabled"] is False and ac_snap["scene_enabled"] is True


def test_sre_switch_repo_off_overrides_scene(store):
    meta_switch.set_scene(se.SWITCH_PREFIX, "scene-1", True)
    meta_switch.set_repo(se.SWITCH_PREFIX, "gitcode:o/r", False)
    snap = meta_switch.snapshot(se.SWITCH_PREFIX, "gitcode:o/r", "scene-1", default=True)
    assert snap["effective_enabled"] is se.is_enabled("gitcode:o/r", "scene-1") is False
