import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
APP_JS = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "app.js")
API_JS = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "api.js")


def _src(p):
    return open(p, encoding="utf-8").read()


def _fn(src, name):
    i = src.index("function " + name + "(")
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


def test_paint_filters_by_org_scope_without_fallback():
    body = _fn(_src(APP_JS), "_paintSidebarRepoOptions")
    assert "_scopeSidebarRepos(repos, _orgState)" in body, \
        "渲染前必须按显式组织就绪状态求可见集合"
    scope = _fn(_src(APP_JS), "_scopeSidebarRepos")
    assert "_scopedRepoList(repos, ctx)" in scope, "组织作用域过滤是基线逻辑，必须保留"
    assert "return null" in scope, "组织未就绪必须返回哨兵，不得画全量"
    assert "repos.length" not in scope, "不得再引入「过滤后为空就换全量」的回落分支"
    assert ".slice()" not in scope, "未就绪时不得回落为全量副本"
    assert "if (_scoped" not in body and "if (!_scoped" not in body, \
        "渲染入口不得再保留「过滤后为空就换全量」的分支"


def test_render_draws_once_and_never_refetches():
    body = _fn(_src(APP_JS), "_renderSidebarRepoOptions")
    assert "API.get(" not in body, "渲染函数不得自行再拉一次清单（会绕开组织口径）"
    assert "_paintSidebarRepoOptions()" in body


def test_init_sidebar_repos_uses_org_scoped_request():
    body = _fn(_src(APP_JS), "initSidebarRepos")
    assert "API.get('/repos/managed')" in body
    assert "getAccountWide" not in body
    assert "回落到个人空间" not in body, "不得自动切换组织上下文"


def test_repo_lists_always_send_org_header():
    src = _src(API_JS)
    assert "X-Org-ID" in src
    assert "_isAccountWidePath" not in src
    assert "_isRepoListPath" not in src, "不得再有「仓库清单空列表就不带组织头重取」的特例"
    assert "_makeHeaders(true)" not in _fn(src, "_get"), "仓库清单请求必须走同一套组织头"


def test_make_headers_reads_current_org():
    body = _fn(_src(API_JS), "_makeHeaders")
    assert "localStorage.getItem('current_org_id')" in body
    assert "X-Org-ID" in body
