
from . import base

API_BASE = "https://gitcode.com/api/v5"

COMMIT_DETAIL_PARAMS = {"show_diff": "true"}

# 来源=厂商 API 文档（五源②）：show_diff=true 时 files 字段至多 100 个变更文件名；
# 本地存档 docs/new-version/gitcode-api-guidance.md；
# https://docs.gitcode.com/docs/apis/get-api-v-5-repos-owner-repo-commits-sha
COMMIT_FILES_UPSTREAM_CAP = 100

COMMIT_DETAIL_FALLBACK_COMPARE = True

def request(method, url, token, body=None, timeout=None):
    from src.domains.mgmt.public import gitcode_req, gitcode_req_form
    _body = None if method == "GET" or body is None else body
    if method == "POST" and _body is not None and url.rstrip("/").endswith("/labels"):
        return gitcode_req_form(method, url, token, _body)
    if timeout is None:
        return gitcode_req(method, url, token, _body)
    return gitcode_req(method, url, token, _body, timeout=timeout)


def bot_token(repo_key):
    from src.domains.mgmt.public import get_gitcode_token
    return get_gitcode_token(repo_key=repo_key) or ""

def user_token(username, user_id):
    from src.api.deps import get_user_token_with_refresh
    return get_user_token_with_refresh(username, user_id=user_id)

def _gc_inner_nums(owner_repo, nums):
    return ",".join(f"{owner_repo}#{n}" for n in nums)

def _gc_related(v, neutral, native, ctx):
    native["inner_issue_nums"] = _gc_inner_nums(ctx.get("owner_repo", ""), v)

_QUERY_STATE = {"open": "opened", "closed": "closed", "all": "all"}

_UPDATE_STATE = {
    "open": "reopen", "opened": "reopen", "reopen": "reopen",
    "closed": "close", "close": "close",
}

def _gc_priority_severity(value, neutral, native, ctx):
    # 上游创建契约的优先级入参是 `issue_severity`（企业空间配置的 ID 文本），
    # 回读字段 `priority` 是整数——按 ID 文本转发，写后由调用方回读比对。
    native["issue_severity"] = str(value)


_RULES = {
    ("issues", "query"): {"state": {"native": "state", "values": _QUERY_STATE}},
    ("issues", "create"): {
        "title": "title",
        "body": "body",
        "assignee": "assignee",
        "priority": {"native": "issue_severity", "transform": _gc_priority_severity},
        "issue_type": "issue_type",
    },
    ("issues", "update"): {
        "labels": "labels",
        "assignee": "assignee",
        "milestone_id": "milestone",
        "state": {"native": "state", "values": _UPDATE_STATE},
        "body": "body",
    },
    ("pulls", "create"): {
        "title": "title",
        "head": "head",
        "base": "base",
        "body": "body",
        "related_issue_nums": {"native": "inner_issue_nums", "transform": _gc_related},
        "auto_close_issues": "close_related_issue",
        "prune_source_branch": "prune_source_branch",
    },
}

def translate(resource: str, op: str, neutral: dict, ctx: dict) -> dict:
    return base.apply_rules(_RULES.get((resource, op), {}), neutral, ctx)


PULL_IDENTITY_DIALECT = "github"


def query_state(state: str) -> str:
    return _QUERY_STATE.get(state, state)

LABEL_COLOR_PREFIX_HASH = True

MILESTONE_DUE_DATE_ONLY = True

MILESTONE_DUE_ON_REQUIRED = True

MILESTONE_CREATE_RESOLVE_ID = True

MILESTONE_UPDATE_FULL_REQUIRED = True

MILESTONE_UPDATE_PRESERVE_STATE = True

MILESTONE_VERIFY_READBACK = True

MILESTONE_ID_RESOLVE_TO_NUMBER = True

SETTINGS_TOKEN_FIELD_SUFFIX = "token"

ISSUE_UPDATE_OWNER_PATH = True

ISSUE_BODY_REPO_BARE = True

PR_COMMENT_ID_HEX = True

HOSTING_FULL_FLOW = True

LEGACY_REPO_TOKEN_GETTER = True

AUTO_CLOSE_ISSUES_AT_CREATE = True

PR_WEB_PATH = "merge_requests"


def repo_segment(owner: str, repo: str) -> str:
    import urllib.parse
    return (f"repos/{urllib.parse.quote(owner, safe='')}/"
            f"{urllib.parse.quote(repo, safe='')}")


CHECK_RUNS_VIA_ACTIONS = True
STATUS_NATIVE = True
STATUS_RESOLVE_SHA = True
PR_ISSUE_LINK_NATIVE = True
