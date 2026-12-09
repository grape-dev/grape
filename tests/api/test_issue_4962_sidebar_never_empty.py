"""基线口径守卫（最终版）：仓库下拉严格按当前组织作用域过滤，不做任何“为空回落全量”的兜底。

现场教训：为一处“下拉为空”而在前端/接口层加过多种回落（账号级拉取、空列表不带组织头、
过滤裁空后回落全量、空列表再拉一次），等于把 weekly-13 的组织隔离语义改掉。最终口径：
- 前端渲染必须调用 _repoInOrgScope 过滤，且不得出现“过滤后为空就换全量”的分支；
- 渲染函数只画一次，不许“空列表再拉一次”；
- 仓库清单请求一律带 X-Org-ID，没有“空列表不带组织头重取”的特例。
"""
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
    # Issue #5483：组织作用域过滤收敛到唯一入口 _scopedRepoList（内部调用 _repoInOrgScope），
    # 仍不得出现「过滤后为空就换全量」的兜底分支。
    assert "_scopedRepoList(repos)" in body, "组织作用域过滤是基线逻辑，必须保留"
    assert "if (_scoped" not in body and "if (!_scoped" not in body, \
        "不得引入「过滤后为空就换全量」的分支"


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