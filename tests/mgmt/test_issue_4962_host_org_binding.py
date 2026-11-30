"""Issue #4962 联调回归：在组织上下文里托管的仓库必须归属该组织。

现场：在某组织（org-a）页点“托管”，提示成功，但 managed_repos.org_id 落成 ''，
组织页/组织仓库地图永远看不到这个仓库（根因：/repos/host 的 _org_id 恒为空）。
"""
import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
REPOS_PY = os.path.join(ROOT, "src", "domains", "mgmt", "routes", "repos.py")
VUE = os.path.join(ROOT, "src", "api", "frontend", "app", "src", "views", "ReposView.vue")


def test_repo_action_accepts_org_id():
    src = open(REPOS_PY, encoding="utf-8").read()
    m = re.search(r"class RepoAction\(BaseModel\):(.*?)\n\n", src, re.S)
    assert m, "RepoAction 定义缺失"
    assert 'org_id: str = ""' in m.group(1), "RepoAction 必须接受可选 org_id（组织页托管时前端带上）"


def test_host_repo_uses_body_org_and_validates_membership():
    src = open(REPOS_PY, encoding="utf-8").read()
    i = src.index("def host_repo(")
    body = src[i:i + 4000]
    assert 'getattr(body, "org_id"' in body, "必须优先用请求体里的 org_id"
    assert "get_member_role" in body, "显式 org_id 必须校验成员关系，否则可跨组织托管"
    assert "ORG_NOT_MEMBER" in body


def test_frontend_sends_current_org_on_host():
    src = open(VUE, encoding="utf-8").read()
    i = src.index("function hostAndSelect(")
    body = src[i:i + 1200]
    assert "current_org_id" in body and "org_id:" in body, "前端托管时必须带当前组织"
