import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
APP_JS = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "app.js")


def _src():
    return open(APP_JS, encoding="utf-8").read()


def _fn_body(name):
    src = _src()
    i = src.index("function " + name)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[j:k]
    raise AssertionError("unbalanced braces")


def test_nav_auto_picks_repo_before_toasting():
    body = _fn_body("nav")
    assert "ensureCurrentRepo(" in body, "进入仓库维度视图前必须先自动选仓库"
    assert body.count("ensureCurrentRepo(") >= 2, "两处「无仓库」分支都要自愈，不能只改一处"
    assert re.search(r"nav\(view\)", body), "选中仓库后必须重新 nav(view) 才会真正渲染"


def test_default_repo_prefers_favorites():
    body = _fn_body("_pickDefaultRepo")
    assert "is_favorite" in body, "默认仓库必须关注优先（与列表口径一致）"
    assert re.search(r"fa\s*!==\s*fb", body), "关注优先要作为第一排序键"


def test_no_implicit_org_switch_in_init_sidebar():
    body = _fn_body("initSidebarRepos")
    assert "回落到个人空间" not in body
    assert "is_personal" not in body
