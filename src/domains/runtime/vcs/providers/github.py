import re

from . import base

API_BASE = "https://api.github.com"

# 来源=厂商 API 文档（五源②）：默认 JSON 响应 files 单页至多 300 个（Link 分页最多 3000）；
# https://docs.github.com/en/rest/commits/commits#get-a-commit
COMMIT_FILES_UPSTREAM_CAP = 300

SETTINGS_TOKEN_FIELD_SUFFIX = "token"

LABELS_ARRAY_FORM = True

MILESTONE_DUE_TIME_ONLY = True

MILESTONE_VERIFY_READBACK = True


CLOSING_REFS_AUTO_CLOSE_DEFAULT = True

_CLOSING_REF_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*[:：]?\s*#(\d+)",
    re.IGNORECASE,
)


def _strip_closing_refs(body: str) -> str:
    _stripped = _CLOSING_REF_RE.sub("", body or "")
    return re.sub(r"\n{3,}", "\n\n", _stripped)


def request(method, url, token, body=None, timeout=None):
    from src.domains.mgmt.public import _github_req
    if timeout is None:
        return _github_req(method, url, token, body)
    return _github_req(method, url, token, body, timeout=timeout)


def bot_token(repo_key):
    from src.domains.mgmt.public import get_github_token
    return get_github_token(repo_key=repo_key) or ""


def user_token(username, user_id):
    from src.api.deps import get_user_token_for
    return get_user_token_for(username, user_id=user_id, provider="github") or ""


def _assignee_list(v, neutral, native, ctx):
    native["assignees"] = [v] if isinstance(v, str) else (v or [])


def _gh_close_body(nums, neutral, native, ctx):
    body = neutral.get("body") or ""
    close_nums = ctx.get("close_issue_nums")
    if close_nums is None:
        close_nums = nums
    if neutral.get("auto_close_issues") is False:
        body = _strip_closing_refs(body)
        line = " ".join(f"Related to #{n}" for n in nums)
    else:
        _existing = {str(n) for n in _CLOSING_REF_RE.findall(body)}
        line = " ".join(f"Closes #{n}" for n in close_nums if str(n) not in _existing)
    native["body"] = (body.rstrip() + "\n\n" + line).strip() if line else body


def _gh_auto_close(value, neutral, native, ctx):
    if value is False and "body" in native:
        native["body"] = _strip_closing_refs(native["body"]).rstrip()


_QUERY_STATE = {"open": "open", "closed": "closed", "all": "all"}
_UPDATE_STATE = {
    "open": "open", "opened": "open", "reopen": "open",
    "closed": "closed", "close": "closed",
}

_RULES = {
    ("issues", "query"): {"state": {"native": "state", "values": _QUERY_STATE}},
    ("issues", "create"): {
        "title": "title",
        "body": "body",
        "assignee": {"native": "assignees", "transform": _assignee_list},
        "assignees": {"native": "assignees", "transform": _assignee_list},
    },
    ("issues", "update"): {
        "labels": "labels",
        "assignee": {"native": "assignees", "transform": _assignee_list},
        "assignees": {"native": "assignees", "transform": _assignee_list},
        "milestone_id": "milestone",
        "state": {"native": "state", "values": _UPDATE_STATE},
        "body": "body",
    },
    ("pulls", "create"): {
        "title": "title",
        "head": "head",
        "base": "base",
        "body": "body",
        "related_issue_nums": {"native": None, "transform": _gh_close_body},
        "auto_close_issues": {"native": None, "transform": _gh_auto_close},
        "prune_source_branch": {"native": None},
    },
}


def default_rule_fields(resource: str, op: str) -> set:
    return set(_RULES.get((resource, op), {}).keys())


def translate(resource: str, op: str, neutral: dict, ctx: dict) -> dict:
    return base.apply_rules(_RULES.get((resource, op), {}), neutral, ctx)


PULL_IDENTITY_DIALECT = "github"


def query_state(state: str) -> str:
    return _QUERY_STATE.get(state, state)

HOSTING_FULL_FLOW = True

PR_WEB_PATH = "pull"


def repo_segment(owner: str, repo: str) -> str:
    import urllib.parse
    return (f"repos/{urllib.parse.quote(owner, safe='')}/"
            f"{urllib.parse.quote(repo, safe='')}")


CHECK_RUNS_NATIVE = True
STATUS_NATIVE = True
PR_ISSUE_LINK_NATIVE = False
