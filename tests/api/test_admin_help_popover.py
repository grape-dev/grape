from pathlib import Path

HELP = Path(__file__).resolve().parents[2] / "src/api/frontend/app/src/components/ui/AGHelp.vue"


def test_help_popover_escapes_clipping_containers():
    text = HELP.read_text(encoding="utf-8")
    assert "Teleport" in text, "气泡没有 Teleport 到 body（会被 overflow:hidden 祖先裁掉）"
    assert "position: fixed" in text, "气泡不是 fixed 定位"
    assert "z-index: 3000" in text, "气泡 z-index 太低，可能被页面元素覆盖"
    assert "position: absolute" not in text, "仍残留 absolute 定位（会被容器裁切）"


def test_help_popover_repositions_on_scroll_and_resize():
    text = HELP.read_text(encoding="utf-8")
    assert "addEventListener('scroll'" in text and "addEventListener('resize'" in text
    assert "getBoundingClientRect" in text, "没有按锚点计算位置"
