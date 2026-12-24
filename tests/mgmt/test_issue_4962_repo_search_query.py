import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.mgmt.routes import repos as repos_mod

ROWS = [
    {"repo_key": "gitcode:grape-dev/grape", "full_name": "grape-dev/grape", "name": "grape"},
    {"repo_key": "gitee:probe/my-repo", "full_name": "probe/my-repo", "name": "my-repo"},
    {"repo_key": "gitcode:me/Alpha", "full_name": "me/Alpha", "name": "Alpha"},
]


def _keys(q):
    return [r["repo_key"] for r in repos_mod._filter_by_query(ROWS, q)]


def test_query_matches_provider_prefix_from_repo_key():
    assert _keys("gitcode:") == ["gitcode:grape-dev/grape", "gitcode:me/Alpha"]
    assert _keys("gitee:") == ["gitee:probe/my-repo"]


def test_query_matches_owner_segment_from_repo_key():
    assert _keys("probe/") == ["gitee:probe/my-repo"]


def test_query_still_matches_name_and_full_name():
    assert _keys("my-repo") == ["gitee:probe/my-repo"]
    assert _keys("grape-dev") == ["gitcode:grape-dev/grape"]
    assert _keys("alpha") == ["gitcode:me/Alpha"], "名称匹配必须大小写不敏感"


def test_query_trim_and_empty_and_miss():
    assert _keys("  grape  ") == ["gitcode:grape-dev/grape"], "trim 首尾空白后仍命中"
    assert _keys("") == [r["repo_key"] for r in ROWS], "空 q 不过滤"
    assert _keys("   ") == [r["repo_key"] for r in ROWS], "全空白 q 不过滤"
    assert _keys("zzz-not-there") == [], "无命中返回空"


def test_frontend_matcher_is_single_source():
    shell = os.path.join(ROOT, "src", "api", "frontend", "shell")
    helper = os.path.join(shell, "js", "repo-search.js")
    assert os.path.isfile(helper), "缺少唯一匹配实现 js/repo-search.js"

    with open(os.path.join(shell, "js", "app.js"), encoding="utf-8") as fh:
        app_js = fh.read()
    assert "window.grapeRepoMatchesQuery" in app_js, "侧边栏未调用唯一实现"

    dash = os.path.join(ROOT, "src", "api", "frontend", "app", "src", "views", "DashboardView.vue")
    with open(dash, encoding="utf-8") as fh:
        dash_src = fh.read()
    assert "window.grapeRepoMatchesQuery" in dash_src, "工作台未调用唯一实现"

    with open(os.path.join(shell, "index.html"), encoding="utf-8") as fh:
        assert re.search(r"repo-search\.js\?v=\d+", fh.read()), "index.html 未加载 repo-search.js"
