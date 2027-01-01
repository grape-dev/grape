"""``recompute_frontend_bundle_ratchet`` 写冻结表时的格式契约。

背景：``_rewrite_tables`` 原先用 ``repr()`` 拼可空字符串，而 ``repr("962cca21")``
产出的是单引号 ``'962cca21'``。于是哪怕源与产物都没变，只要跑一次重算，表里所有
「带注入键」的行都会被改一遍——只为把双引号换成单引号。实际踩到的 diff 是 32 行，
其中 30 行纯噪音，真正的两个键变化被埋在里面，评审时几乎看不出生成器动了什么。

冻结表是**评审对象**，生成器必须收敛到一种写法：数据未变 → 文件字节不变。
"""

import importlib.util
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "recompute_frontend_bundle_ratchet.py"
RATCHET = REPO / "tests" / "api" / "test_frontend_bundle_source_ratchet.py"

sys.path.insert(0, str(REPO / "scripts"))

# repr("962cca21") == "'962cca21'" —— 冻结表里的键只能是 8 位小写十六进制，出现
# 一对单引号把这些字符括起来，就是 repr 留下的痕迹。
_SINGLE_QUOTED_KEY = re.compile(r"'[0-9a-f]{8}'")


def _load():
    spec = importlib.util.spec_from_file_location("recompute_ratchet_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _copy_table(tmp_path: Path) -> Path:
    target = tmp_path / "test_frontend_bundle_source_ratchet.py"
    target.write_text(RATCHET.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def test_quoted_prefers_double_quotes():
    mod = _load()
    assert mod._quoted("962cca21") == '"962cca21"'
    assert mod._quoted(None) == "None"
    assert mod._quoted("") == "None"


def test_rewrite_leaves_canonical_table_byte_identical(tmp_path, monkeypatch):
    """数据没变时重算必须一个字节都不动 —— 这条能挡住引号噪音型回归。"""
    mod = _load()
    target = _copy_table(tmp_path)
    monkeypatch.setattr(mod, "TEST_FILE", target)

    import frontend_bundle_source as shared

    before = target.read_bytes()
    mod._rewrite_tables(shared.bundles())
    after = target.read_bytes()
    if before != after:
        added = [
            ln for ln in after.decode().splitlines() if ln not in before.decode().splitlines()
        ]
        pytest.fail(
            "重算在源与产物均未变的情况下仍改写了冻结表（纯格式噪音，"
            f"共 {len(added)} 行）。首行样例：{added[:1]}"
        )


def test_rewrite_emits_no_repr_quotes(tmp_path, monkeypatch):
    """写出的表里不允许出现 repr 风格的单引号键值（8 位十六进制）。"""
    mod = _load()
    target = _copy_table(tmp_path)
    monkeypatch.setattr(mod, "TEST_FILE", target)

    import frontend_bundle_source as shared

    mod._rewrite_tables(shared.bundles())
    text = target.read_text(encoding="utf-8")
    bad = [ln.strip() for ln in text.splitlines() if _SINGLE_QUOTED_KEY.search(ln)]
    assert not bad, (
        "冻结表里出现单引号键值（repr 痕迹，换台机器重算就会整表漂移）:\n"
        + "\n".join(bad[:5])
    )
