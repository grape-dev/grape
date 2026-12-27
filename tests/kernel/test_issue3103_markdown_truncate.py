from src.kernel.markdown_truncate import DEFAULT_SUMMARY_CHARS, truncate_markdown


def _classify_block():
    return (
        "```python\n"
        "def classify(value):\n"
        "    if value:\n"
        "        return {\"label\": value}\n"
        "    return {\"label\": \"none\"}\n"
        "```"
    )


def test_mid_codeblock_cut_backs_up_to_complete_boundary():
    content = (
        "# Graph\n\n## Contract\n"
        "intro paragraph\n\n"
        + _classify_block()
        + "\n\n## Footer\ntail paragraph\n"
    )
    limit = content.index("def classify") + 20
    marker = "\n...(已截断)"
    out = truncate_markdown(content, limit, marker)
    assert out.endswith(marker)
    assert out[:-len(marker)] == "# Graph\n\n## Contract\nintro paragraph"
    assert "def classify" not in out


def test_truncation_preserves_complete_codeblock_and_paragraph_boundary():
    content = (
        "# Graph\n\n## Contract\nintro paragraph\n\n"
        + _classify_block()
        + "\n\n## Footer\nfirst tail paragraph\n\nsecond tail paragraph\n"
    )
    limit = content.index("second tail") + 4
    out = truncate_markdown(content, limit)
    assert out == content[:content.index("\n\nsecond tail")]
    assert _classify_block() in out
    assert out.count("```") == 2
    assert "second tail" not in out


def test_single_block_char_fallback_and_non_positive_limit():
    long_paragraph = "x" * 50
    assert truncate_markdown(long_paragraph, 12) == "x" * 12
    short = "# Graph\n\nshort"
    assert truncate_markdown(short, 0) == short
    assert truncate_markdown(short, -1) == short
    assert truncate_markdown(short, DEFAULT_SUMMARY_CHARS) == short
    assert DEFAULT_SUMMARY_CHARS == 8000
