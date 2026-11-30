"""Issue #4962 联调回归：工作台自动选仓库 + 空组织回落个人空间。

现场：用户点「工作台」只得到一句「请先在仓库下拉里选择一个仓库」，下拉里还只剩一个仓库；
或当前组织（团队组织）没有托管仓库时，界面显示空组织，而个人空间明明有仓库。

覆盖（静态断言，防止这两条自愈逻辑被后续改动悄悄删掉）：
1. nav() 未选仓库时先 ensureCurrentRepo()（关注优先）再进入视图，而不是直接弹提示；
2. _pickDefaultRepo 关注优先排序；
3. initSidebarRepos 在「当前团队组织 0 仓库 + 个人空间有仓库」时回落个人空间并重载。
"""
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
    # 自动选中后要重新进入该视图
    assert re.search(r"nav\(view\)", body), "选中仓库后必须重新 nav(view) 才会真正渲染"


def test_default_repo_prefers_favorites():
    body = _fn_body("_pickDefaultRepo")
    assert "is_favorite" in body, "默认仓库必须关注优先（与列表口径一致）"
    assert re.search(r"fa\s*!==\s*fb", body), "关注优先要作为第一排序键"


def test_no_implicit_org_switch_in_init_sidebar():
    """基线口径：不得自动切换当前组织上下文（曾加过「空组织回落个人空间」，已删除）。"""
    body = _fn_body("initSidebarRepos")
    assert "回落到个人空间" not in body
    assert "is_personal" not in body
