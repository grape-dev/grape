"""L0：能力/平台判定形态防回潮（冻结存量白名单、新增即红）。

锚定「判定形态」而非裸平台名：`hasattr(adapter, "list_templates")` /
`platform == "cubesandbox"` 这类编译期探测/静态分派链会被 frontier 记录；
docstring/注释里的合法提及不误伤。

现状已有散点（存量），本守卫只锁「不新增」：白名单按文件计数，收敛（减少）
不误红——合法删除死代码是设计允许的。新增即红。
"""
from __future__ import annotations

import pytest

from scripts.sandbox_manifest_drift import (
    _SCATTER_WHITELIST,
    _SCATTER_PATTERNS,
    scan_scatter,
)


def test_scan_scatter_detects_known_patterns():
    """扫描器自检：三类判定形态都能被 pattern 命中。"""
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
    """当前树散布判定不得超出冻结白名单（新增即红）。"""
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
    """白名单条目必须对应真实存量——条目失效（纯虚设）时收紧基线。"""
    found = scan_scatter()
    dead = []
    for rel, kinds in _SCATTER_WHITELIST.items():
        for kind, count in kinds.items():
            if found.get(rel, {}).get(kind, 0) < count:
                dead.append(f"{rel}:{kind} frozen={count} actual={found.get(rel, {}).get(kind, 0)}")
    assert dead == [], "白名单存在失效条目（请收紧 _SCATTER_WHITELIST）:\n" + "\n".join(dead)


def test_artificial_scatter_addition_is_red(tmp_path):
    """人为造漂移必红：新增一处 hasattr 判定必须被检出。"""
    src = tmp_path / "src" / "domains"
    src.mkdir(parents=True)
    (src / "new_consumer.py").write_text(
        'def f(adapter):\n'
        '    return hasattr(adapter, "list_templates")\n',
        encoding="utf-8",
    )
    found = scan_scatter(str(tmp_path / "src"))
    assert found.get("src/domains/new_consumer.py", {}).get("capability_hasattr") == 1
