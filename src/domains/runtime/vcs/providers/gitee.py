from . import base
import json as _json
import re as _re
import urllib.request as _ur
import urllib.error as _ue
import urllib.parse as _up

from src.domains.mgmt import public as _mgmt_pub
UpstreamAPIError = _mgmt_pub.UpstreamAPIError

API_BASE = "https://gitee.com/api/v5"

ISSUE_UPDATE_OWNER_PATH = True
ISSUE_BODY_REPO_BARE = True
MILESTONE_DUE_ON_REQUIRED = True
PR_COMMENT_ID_HEX = True


def _redact_url(url: str) -> str:
    return _re.sub(r"([?&]access_token=)[^&]+", r"\1***", url)


def request(method, url, token, body=None, timeout=None):
    if token:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}access_token={_up.quote(token, safe='')}"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    data = _json.dumps(body).encode() if body else None
    req = _ur.Request(url, data=data, headers=headers, method=method)
    try:
        with _ur.urlopen(req, timeout=30 if timeout is None else timeout) as resp:
            raw = resp.read().decode()
            return _json.loads(raw) if raw.strip() else {}
    except _ue.HTTPError as e:
        raw = e.read().decode(errors="replace")
        raise UpstreamAPIError(method, _redact_url(url), e.code, raw)
    except _ue.URLError as e:
        raise RuntimeError(f"Cannot reach Gitee API: {e.reason}")


def bot_token(repo_key):
    from src.domains.mgmt.public import get_repo_bot_token
    return get_repo_bot_token(repo_key=repo_key) or ""


def user_token(username, user_id):
    from src.api.deps import get_user_token_for
    return get_user_token_for(username, user_id=user_id, provider="gitee")


_QUERY_STATE = {"open": "open", "closed": "closed", "all": "all"}
_UPDATE_STATE = {"open": "reopen", "opened": "reopen", "reopen": "reopen",
                 "closed": "close", "close": "close"}


def _drop(v, neutral, native, ctx):
    pass


_RULES = {
    ("issues", "query"): {"state": {"native": "state", "values": _QUERY_STATE}},
    ("issues", "create"): {
        "title": "title",
        "body": "body",
        "assignee": "assignee",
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
        "related_issue_nums": {"native": None, "transform": _drop},
        "auto_close_issues": {"native": None, "transform": _drop},
        "prune_source_branch": {"native": None, "transform": _drop},
    },
}


def translate(resource: str, op: str, neutral: dict, ctx: dict) -> dict:
    return base.apply_rules(_RULES.get((resource, op), {}), neutral, ctx)


PULL_IDENTITY_DIALECT = "github"


def query_state(state: str) -> str:
    return _QUERY_STATE.get(state, state)

HOSTING_FULL_FLOW = True

PR_WEB_PATH = "pulls"


def repo_segment(owner: str, repo: str) -> str:
    import urllib.parse
    return (f"repos/{urllib.parse.quote(owner, safe='')}/"
            f"{urllib.parse.quote(repo, safe='')}")


CHECK_RUNS_NATIVE = True
STATUS_NATIVE = False
PR_ISSUE_LINK_NATIVE = False
