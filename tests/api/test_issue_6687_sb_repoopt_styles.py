"""Issue #6687：侧边栏仓选择器置顶按钮的样式不得被同步合并静默丢弃（架构 F1）。

这些规则由 dev 引入（`app.js` 仍在渲染 `.sb-repoopt-row` / `.sb-repoopt-pin` / 内置星形 SVG），
一次 theirs 侧冲突解析把它们丢了，合入后置顶按钮退化成浏览器默认按钮。
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
IDX = ROOT / "src/api/frontend/shell/index.html"
APP = ROOT / "src/api/frontend/shell/js/app.js"

SELECTORS = (
    ".sb-repoopt-row{",
    ".sb-repoopt-row .sb-repoopt{",
    ".sb-repoopt-pin{",
    ".sb-repoopt-pin svg{",
    ".sb-repoopt-pin:hover{",
    ".sb-repoopt-pin.on{",
    ".sb-repoopt-pin.on svg{",
)


def test_repoopt_pin_styles_present():
    html = IDX.read_text(encoding="utf-8")
    missing = [s for s in SELECTORS if s not in html]
    assert not missing, f"index.html 缺少置顶按钮样式（同步合并被丢弃）：{missing}"


def test_app_still_renders_the_classes():
    js = APP.read_text(encoding="utf-8")
    assert "sb-repoopt-row" in js
    assert "sb-repoopt-pin" in js
