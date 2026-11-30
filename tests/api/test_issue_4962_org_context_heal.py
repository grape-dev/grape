"""Issue #4962 联调回归：组织上下文 403 必须带结构化 error_code，前端按码自愈。

背景：仓库被别的账号托管进「当前用户不是成员」的组织后，客户端会把该组织当成
当前上下文，每个请求都带 X-Org-ID，后端一律 403「不是该组织的成员」，
页面表现为「仓库列表正常但工作台/项目报错」。前端据 error_code=ORG_NOT_MEMBER
清掉残留组织并重试一次。

覆盖：
1. 后端 resolve_org_context 对非成员组织抛 403 且 detail.error_code == 'ORG_NOT_MEMBER'；
2. 前端 api.js 按 error_code 判定（中文文案只作兜底），且把「本次请求是否带了
   X-Org-ID」传进 handleResp（重试天然只发生一次，无全局闸）；
3. 五个请求包装器都传了 orgSent（漏一个就会让该方法的自愈失效）。
"""
import os
import re
import sys

import pytest
from starlette.requests import Request

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.api import org_context
from src.domains.mgmt.user import org_db

UID_ME = "4962heal-me"
UID_OTHER = "4962heal-other"
API_JS = os.path.join(ROOT, "src", "api", "frontend", "shell", "js", "api.js")


def _req(org_id: str) -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/api/repos/managed",
        "headers": [(b"x-org-id", org_id.encode())],
        "query_string": b"", "scheme": "http", "server": ("testserver", 80),
        "client": ("127.0.0.1", 1), "root_path": "",
    })


@pytest.fixture()
def foreign_org():
    org = org_db.create_org("heal-org-4962", "heal-org-4962", UID_OTHER)
    try:
        yield str(org["id"])
    finally:
        org_db.delete_org(str(org["id"]))


def test_non_member_org_returns_structured_error_code(foreign_org):
    with pytest.raises(Exception) as ei:
        org_context.resolve_org_context(_req(foreign_org), UID_ME)
    detail = getattr(ei.value, "detail", None)
    assert isinstance(detail, dict), f"应为结构化 detail，实际: {detail!r}"
    assert detail.get("error_code") == "ORG_NOT_MEMBER", detail
    assert detail.get("code") == 403


def test_member_org_resolves_normally(foreign_org):
    org_db.add_org_member(foreign_org, UID_ME, "member")
    try:
        assert org_context.resolve_org_context(_req(foreign_org), UID_ME) == foreign_org
    finally:
        org_db.remove_org_member(foreign_org, UID_ME)


def test_api_js_heals_on_error_code_not_only_message():
    src = open(API_JS, encoding="utf-8").read()
    assert "ORG_NOT_MEMBER" in src, "必须按 error_code 判定，避免后端改文案后静默失效"
    assert "__org_ctx_retried__" not in src, "不要保留全局闸（并发时会导致部分请求仍报错）"
    assert re.search(r"function handleResp\(r, retryFn, orgSent\)", src), "handleResp 需要知道本次是否带了 org 头"


def test_all_five_wrappers_pass_org_header_to_handler():
    src = open(API_JS, encoding="utf-8").read()
    for verb in ("_get", "_post", "_put", "_patch", "_del"):
        # 原签名：把本次实际使用的 X-Org-ID 传给 handleResp（403 自愈的判据）
        pat = re.compile(r"handleResp\(r, \(\) => " + verb + r"\([^)]*\)[^)]*(_org|X-Org-ID)")
        assert pat.search(src), f"{verb} 没有把 X-Org-ID 传给 handleResp，自愈对该方法失效"