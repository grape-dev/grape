from src.domains.runtime.im.adapters.dingtalk.markdown import (
    DINGTALK_MARKDOWN_LIMIT,
    split_markdown,
)


def test_short_text_single_chunk():
    chunks = split_markdown("hello 钉钉")
    assert chunks == ["hello 钉钉"]


def test_empty_text_no_chunks():
    assert split_markdown("") == []


def test_long_text_split_within_limit():
    text = "\n".join(f"行{i}：内容内容内容内容" for i in range(2000))
    chunks = split_markdown(text)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c.encode("utf-8")) <= DINGTALK_MARKDOWN_LIMIT
    assert "".join(chunks).count("```") == text.count("```")


def test_multibyte_not_truncated():
    text = "中" * 20000
    chunks = split_markdown(text, limit=100)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c.encode("utf-8")) <= 100
        assert "\ufffd" not in c
    assert "".join(chunks) == text


def test_fence_closed_when_odd_count():
    text = "# title\n```python\n" + "x = 1\n" * 3000 + "\n```"
    chunks = split_markdown(text, limit=800)
    assert len(chunks) > 1
    for c in chunks:
        assert c.count("```") % 2 == 0


def test_fence_continuation_keeps_code_content():
    text = "```\ncode line\n" * 100
    chunks = split_markdown(text, limit=120)
    assert len(chunks) > 1
    for c in chunks:
        assert c.count("```") % 2 == 0
    assert chunks[1].startswith("```")


def test_fence_closure_exact_15000_boundary():
    text = "# 报告\n\n```go\n" + "fmt.Println(1)\n" * 2500 + "```\n"
    chunks = split_markdown(text)
    assert len(chunks) >= 2
    for c in chunks:
        assert len(c.encode("utf-8")) <= DINGTALK_MARKDOWN_LIMIT
        assert c.count("```") % 2 == 0


def test_single_line_over_limit_hard_split():
    line = "a" * 500
    chunks = split_markdown(line, limit=100)
    assert [len(c) for c in chunks] == [100, 100, 100, 100, 100]
    assert "".join(chunks) == line
