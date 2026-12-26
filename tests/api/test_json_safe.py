import json

import pytest

from src.api.json_safe import SafeJSONResponse, dumps_safe, render_safe


def test_control_chars_round_trip():
    raw = "".join(chr(c) for c in range(0x01, 0x1F)) + "\x00\x7f\n\r\t"
    content = {"body": raw, "nested": [{"text": "a\x02b"}], "num": 1}
    out = dumps_safe(content)
    assert b"\x01" not in out
    parsed = json.loads(out)
    assert parsed == content


def test_lone_surrogate_fallback():
    content = {"body": "bad \ud800 surrogate \udfff"}
    out = dumps_safe(content)
    parsed = json.loads(out)
    assert parsed["body"] == "bad \ud800 surrogate \udfff"


def test_unicode_preserved_when_safe():
    out = dumps_safe({"t": "中文🎉"})
    assert "中文🎉".encode("utf-8") in out


def test_non_dict_content():
    assert json.loads(dumps_safe([{"a": "x\x01"}])) == [{"a": "x\x01"}]
    assert json.loads(dumps_safe("plain")) == "plain"
    assert json.loads(dumps_safe(None)) is None


def test_render_safe_alias():
    assert render_safe({"k": "v\x1f"}) == dumps_safe({"k": "v\x1f"})


def test_response_class_render():
    resp = SafeJSONResponse(content={"body": "line1\nline2\x01"})
    body = resp.body
    parsed = json.loads(body)
    assert parsed["body"] == "line1\nline2\x01"
    assert b"line1\\nline2\\u0001" in body
