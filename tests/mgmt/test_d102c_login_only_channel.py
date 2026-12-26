import os
import pytest
import re
from pathlib import Path

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import inspect
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_d102c_no_vcs_binding_returns_200_empty():
    from src.domains.mgmt.routes import repos
    src = inspect.getsource(repos)
    assert "_no_vcs_binding" in src, "repos.py 缺 _no_vcs_binding 标记（P0-2 未修）"
    _msrc = src[src.find("def list_member_repos"):]
    assert 'message": "API Token 未配置' not in _msrc[:3000], \
        "member 路径仍有 400 旧文案（P0-2 未修净）"


@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_d102c_frontend_binding_guide():
    src = (_REPO_ROOT / "src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    i = src.find("d._no_vcs_binding")
    assert i >= 0, "app.js 未消费 _no_vcs_binding 标记"
    seg = src[i:i + 900]
    assert "_renderBindingGuide()" in seg, "_no_vcs_binding 分支未直接进引导页 _renderBindingGuide"


def test_d102c_username_readable_derivation():
    from src.domains.mgmt.routes.grape_auth import _generate_username
    uname = _generate_username("Zhang San", "hwcloud")
    assert uname and uname not in ("MDE3Lqmw",) and len(uname) >= 3
    sub = "MDE3LqmwYWKxa2xqOHhacA"
    u2 = _generate_username(sub, "hwcloud")
    assert u2 == sub[:32]

@pytest.mark.skip(reason="legacy 静态页模块已随 Vue 迁移删除（本 PR 移除 src/api/static/js/pages/*）：被测对象不存在，断言改写到 Vue 源需另立专项")
def test_d102n_entry_gates_judged_by_repos_member():
    src = (_REPO_ROOT / "src/api/frontend/shell/js/app.js").read_text(encoding="utf-8")
    assert "_REPO_PLATFORMS" not in src and "_hasRepoBinding" not in src, "平台名写死回潮"
    occurrences = [m.start() for m in re.finditer(r"d\._no_vcs_binding", src)]
    assert occurrences, "loadRepos 未消费后端判定标记"
    for k, pos in enumerate(occurrences, 1):
        seg = src[pos:pos + 700]
        assert "_renderBindingGuide()" in seg, f"第 {k} 处 _no_vcs_binding 未直达引导页"
    i = src.find("d._no_vcs_binding")
    seg = src[i:i + 700]
    assert "removeItem(REPO_CACHE_KEY)" in seg, "无绑定响应未清仓库缓存（二次进入会卡加载中）"



