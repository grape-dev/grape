"""Issue #4962 仓库名称搜索：服务端 ?q= 与前端唯一实现同口径（三份变一份的回归）。

背景：收口前同一个关键词在三处结果不同——
  · 服务端 repos::_filter_by_query        → name / full_name
  · 侧边栏 shell/js/app.js::_sidebarRepoMatch → full_name / repo_key
  · 工作台 DashboardView::linkedRepoFilteredOptions → full_name / name
于是搜 "gitcode:"（provider 前缀）只有侧边栏命中，服务端与工作台都返回空。
收口后服务端与前端共用同一规则：name / full_name / repo_key，大小写不敏感 + trim。

覆盖：
- _filter_by_query 按 repo_key（provider 前缀、owner 段）命中；
- 老口径字段（name / full_name）保持命中，不回归；
- 大小写不敏感、trim、空 q 不过滤、无命中返回空；
- 前端唯一实现文件存在且被两个消费方引用（接线断言）。

运行：python3 -m pytest tests/mgmt/test_issue_4962_repo_search_query.py -q
"""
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
    """repo_key 参与匹配：provider 前缀可搜（此前服务端返回空，与侧边栏不一致）。"""
    assert _keys("gitcode:") == ["gitcode:grape-dev/grape", "gitcode:me/Alpha"]
    assert _keys("gitee:") == ["gitee:probe/my-repo"]


def test_query_matches_owner_segment_from_repo_key():
    assert _keys("probe/") == ["gitee:probe/my-repo"]


def test_query_still_matches_name_and_full_name():
    """老口径字段保持命中（不回归）：name 子串 / full_name 子串。"""
    assert _keys("my-repo") == ["gitee:probe/my-repo"]
    assert _keys("grape-dev") == ["gitcode:grape-dev/grape"]
    assert _keys("alpha") == ["gitcode:me/Alpha"], "名称匹配必须大小写不敏感"


def test_query_trim_and_empty_and_miss():
    assert _keys("  grape  ") == ["gitcode:grape-dev/grape"], "trim 首尾空白后仍命中"
    assert _keys("") == [r["repo_key"] for r in ROWS], "空 q 不过滤"
    assert _keys("   ") == [r["repo_key"] for r in ROWS], "全空白 q 不过滤"
    assert _keys("zzz-not-there") == [], "无命中返回空"


def test_frontend_matcher_is_single_source():
    """三份变一份：唯一实现文件存在，且两个前端消费方都调用它（接线断言）。"""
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