"""Issue #6835 — 评论写出前断开「裸 URL + 中文说明」边界。

平台把裸 URL 与紧随的全角括号说明（`.../pull/1（head=…，base=…）`）整体收进
href，点击后按整串路径解析 → 404。写出侧必须在 URL 与 CJK/全角/中文标点之间
补空格：链接仍是纯 URL，说明原样留在正文。显式 markdown 链接与英文半角括号
不能改写（半角括号是链接自身的合法字符/收尾符）。
"""
from src.kernel.url_boundary import separate_bare_url_description


def test_fullwidth_parenthetical_description_is_separated():
    raw = ("https://gitcode.com/L-Seven/gloss/merge_requests/1"
           "（head=feat/issue-1，base=main，5 文件 +2407 行）")
    assert separate_bare_url_description(raw) == (
        "https://gitcode.com/L-Seven/gloss/merge_requests/1 "
        "（head=feat/issue-1，base=main，5 文件 +2407 行）")


def test_cjk_text_directly_after_url_is_separated():
    assert separate_bare_url_description(
        "见 https://gitcode.com/o/r/pull/2已合并") == \
        "见 https://gitcode.com/o/r/pull/2 已合并"


def test_cjk_punctuation_variants_are_separated():
    for punct in ("—", "…", "·", "、", "。", "“", "【", "）"):
        raw = "https://gitcode.com/o/r/pull/5" + punct + "说明"
        out = separate_bare_url_description(raw)
        assert out == "https://gitcode.com/o/r/pull/5 " + punct + "说明", punct


def test_cjk_extension_b_is_separated():
    assert separate_bare_url_description(
        "https://gitcode.com/o/r/pull/6\U00020BB7说明") == \
        "https://gitcode.com/o/r/pull/6 \U00020BB7说明"


def test_explicit_markdown_link_is_untouched():
    raw = "[#1](https://gitcode.com/o/r/pull/1) （head=a）"
    assert separate_bare_url_description(raw) == raw


def test_ascii_halfwidth_parentheses_are_untouched():
    raw = "https://gitcode.com/o/r/wiki/Foo_(bar) 说明"
    assert separate_bare_url_description(raw) == raw
    raw2 = "https://gitcode.com/o/r/pull/3(foo)"
    assert separate_bare_url_description(raw2) == raw2


def test_idempotent_and_empty_safe():
    raw = "https://gitcode.com/o/r/pull/1（head=a）"
    once = separate_bare_url_description(raw)
    assert separate_bare_url_description(once) == once
    assert separate_bare_url_description("") == ""
    assert separate_bare_url_description(None) == ""