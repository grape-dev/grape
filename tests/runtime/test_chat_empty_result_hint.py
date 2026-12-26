import os

_REPO = os.path.join(os.path.dirname(__file__), "..", "..")
_CHAT = os.path.join(_REPO, "src", "domains", "runtime", "routes", "chat.py")


def test_empty_result_fallback_is_not_done():
    with open(_CHAT, encoding="utf-8") as _chat_f:
        src = _chat_f.read()
    assert 'final_text = "Done"' not in src, "空结果兜底不得写死 \"Done\""
    assert '_final_text = "Done"' not in src, "空结果兜底不得写死 \"Done\""
    assert src.count('_EMPTY_RESULT_TEXT') >= 4
    m = [ln for ln in src.splitlines() if ln.strip().startswith("_EMPTY_RESULT_TEXT =")]
    assert m and "Done" not in m[0].split("=", 1)[1], "兜底文案不得是 \"Done\""
