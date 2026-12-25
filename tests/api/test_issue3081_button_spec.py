import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CSS = ROOT / "src" / "api" / "frontend" / "app" / "src" / "styles" / "global" / "app.css"
APP = ROOT / "src" / "api" / "frontend" / "app" / "src"


def _css() -> str:
    return CSS.read_text(encoding="utf-8", errors="ignore")


def _blocks(css: str, selector_re: str):
    out = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        sel, body = m.group(1).strip(), m.group(2)
        if re.search(selector_re, sel):
            out.append((sel, body))
    return out


def test_container_rules_have_no_size_declarations():
    css = _css()
    for sel_re in (r"\.cd \.bt-p", r"\.srow ~ \.bt"):
        for sel, body in _blocks(css, sel_re):
            lowered = body.lower()
            assert "padding" not in lowered, f"{sel} 仍声明 padding（容器派生尺寸）"
            assert "font-size" not in lowered, f"{sel} 仍声明 font-size"
            assert "min-height" not in lowered, f"{sel} 仍声明 min-height"


def test_size_vars_and_three_tiers_exist():
    css = _css()
    for var in ("--btn-h", "--btn-h-sm", "--btn-h-xs",
                "--btn-pad-x", "--btn-pad-x-sm", "--btn-pad-x-xs",
                "--btn-fs", "--btn-fs-sm", "--btn-fs-xs"):
        assert var in css, f"单一源缺少变量 {var}"
    for tier in (r"\.bt\b", r"\.bt\.bt-s", r"\.bt\.bt-xs"):
        blocks = _blocks(css, tier)
        assert any("var(--btn-h" in b for _, b in blocks), f"{tier} 未使用尺寸变量"


def test_templates_have_no_inline_button_sizes():
    bad = []
    for f in APP.rglob("*.vue"):
        text = f.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'<button[^>]*class="[^"]*\bbt\b[^"]*"[^>]*style="([^"]*)"', text, re.S):
            style = m.group(1)
            if re.search(r"(font-size|padding)\s*:", style):
                bad.append(f"{f.relative_to(ROOT)}: {style[:60]}")
    assert not bad, "按钮仍带内联尺寸（应改用 .bt / .bt-s / .bt-xs）：\n" + "\n".join(bad)


def test_no_uncoloured_buttons():
    import json
    colours = ("bt-p", "bt-o", "bt-r", "bt-g", "bt-tg")
    bad = []
    for f in APP.rglob("*.vue"):
        text = f.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'<button[^>]*class="([^"]*)"', text, re.S):
            classes = m.group(1).split()
            if "bt" not in classes:
                continue
            if not any(c in classes for c in colours):
                bad.append(f"{f.relative_to(ROOT)}: {' '.join(classes)}")
    assert not bad, "存在无颜色修饰的 .bt 按钮（会落回 UA 灰底）：\n" + "\n".join(bad)


def test_row_container_single_source():
    css = _css()
    for var in ("--row-pad-y", "--row-pad-x", "--row-radius", "--row-gap", "--row-min-h"):
        assert var in css, f"行容器单一源缺少变量 {var}"
    shared = re.search(r":root \.ac__prow,\s*:root \.cred-row\s*\{([^}]*)\}", css)
    assert shared, "app.css 缺少 .ac__prow / .cred-row 共用行容器规则"
    body = shared.group(1)
    for prop in ("min-height", "padding", "gap", "border-radius"):
        assert prop in body, f"行容器单一源缺少 {prop}"
    for rel, cls in (("views/AccountView.vue", r"\.ac__prow \{"),
                     ("components/CredRepoRow.vue", r"\.cred-row \{")):
        m = re.search(cls + r"([^}]*)\}", (APP / rel).read_text(encoding="utf-8"))
        if m:
            scoped_body = m.group(1)
            for prop in ("padding", "min-height", "border-radius"):
                assert prop not in scoped_body, f"{rel} 的 {cls} 仍声明 {prop}（应交给 §23c）"


def test_account_row_four_states_have_avatar_slot():
    text = (APP / "views" / "AccountView.vue").read_text(encoding="utf-8")
    start = text.index('class="ac__prow ac__prow--expired"')
    tail = text[start:]
    end = tail.index('v-else-if="isBound(p.provider)"')
    block = tail[:end]
    assert "ac__avatar" in block, "过期态缺少头像占位（四态 grid 第一列会错位）"
