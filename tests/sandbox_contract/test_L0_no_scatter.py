from __future__ import annotations

import pytest

from scripts.sandbox_manifest_drift import (
    _SCATTER_WHITELIST,
    _SCATTER_PATTERNS,
    scan_scatter,
)


def test_scan_scatter_detects_known_patterns():
    sample = (
        'if not hasattr(adapter, "list_templates"):\n'
        "    pass\n"
        'if platform == "cubesandbox":\n'
        "    pass\n"
    )
    hits = {kind: len(pattern.findall(sample)) for kind, pattern in _SCATTER_PATTERNS}
    assert hits["capability_hasattr"] == 1
    assert hits["platform_eq"] == 1


def test_no_new_scatter_beyond_frozen_whitelist():
    found = scan_scatter()
    violations = []
    for rel in sorted(set(found) | set(_SCATTER_WHITELIST)):
        got = found.get(rel, {})
        want = _SCATTER_WHITELIST.get(rel, {})
        for kind in sorted(set(got) | set(want)):
            if got.get(kind, 0) > want.get(kind, 0):
                violations.append(
                    f"{rel} kind={kind} count={got.get(kind, 0)} "
                    f"> frozen={want.get(kind, 0)}")
    assert violations == [], "检测到新增能力/平台判定散布:\n" + "\n".join(violations)


def test_whitelist_has_no_dead_entries():
    found = scan_scatter()
    dead = []
    for rel, kinds in _SCATTER_WHITELIST.items():
        for kind, count in kinds.items():
            if found.get(rel, {}).get(kind, 0) < count:
                dead.append(f"{rel}:{kind} frozen={count} actual={found.get(rel, {}).get(kind, 0)}")
    assert dead == [], "白名单存在失效条目（请收紧 _SCATTER_WHITELIST）:\n" + "\n".join(dead)


def test_artificial_scatter_addition_is_red(tmp_path):
    src = tmp_path / "src" / "domains"
    src.mkdir(parents=True)
    (src / "new_consumer.py").write_text(
        'def f(adapter):\n'
        '    return hasattr(adapter, "list_templates")\n',
        encoding="utf-8",
    )
    found = scan_scatter(str(tmp_path / "src"))
    assert found.get("src/domains/new_consumer.py", {}).get("capability_hasattr") == 1
