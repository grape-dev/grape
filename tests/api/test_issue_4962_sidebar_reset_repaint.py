"""Issue #4962 回归：清空侧边栏搜索词必须重绘下拉（评审提出）。"""
import re
from pathlib import Path

APP_JS = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "shell" / "js" / "app.js"


def _fn_body(name):
    src = APP_JS.read_text(encoding="utf-8")
    i = src.index("function " + name)
    depth, j = 0, src.index("{", i)
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[j:k]
    raise AssertionError("unbalanced braces")


def test_reset_sidebar_repo_search_repaints_options():
    body = _fn_body("_resetSidebarRepoSearch")
    assert "_sidebarReposQuery = ''" in body
    assert "_paintSidebarRepoOptions()" in body, "清空搜索词后必须重绘，否则列表停在旧搜索结果"


def test_index_html_keeps_workbench_visibility_rules():
    html = (APP_JS.parent.parent / "index.html").read_text(encoding="utf-8")
    for rule in (".sb,.mn{display:none}",
                 '[data-logged-in="1"] .auth-page{display:none}',
                 '[data-logged-in="1"] .sb{display:flex}',
                 '[data-logged-in="1"] .mn{display:flex}',
                 "html.i18n-loading [data-i18n]{visibility:hidden}",
                 "#browserUpgrade{display:none}"):
        assert rule.replace(" ", "") in html.replace(" ", ""), f"index.html 缺少既有规则: {rule}"


def test_index_html_has_single_reposearch_style_block():
    html = (APP_JS.parent.parent / "index.html").read_text(encoding="utf-8")
    # 只允许一份搜索框样式（此前两个 <style> 块重复定义、注释互相矛盾）。
    # Issue #5269 把搜索框从 .sb-sel 移进 body 级弹层，选择器随之改为
    # .sb-repopanel .sb-reposearch；断言按「规则唯一」而不是「旧祖先选择器」。
    assert html.count(".sb-reposearch{") == 1, "搜索框样式只能有一份"
    # 且这一份必须只走主题令牌（架构 D2：不写死 rgba、不用 !important）
    i = html.index(".sb-reposearch{")
    end = html.index("}", i)
    decls = html[i:end + 1]
    import re as _re
    decls = _re.sub(r"/\*.*?\*/", "", decls, flags=_re.S)  # 注释里的自述不算声明
    assert "rgba(" not in decls, "搜索框样式不得写死 rgba"
    assert "!important" not in decls, "搜索框样式不得用 !important"
