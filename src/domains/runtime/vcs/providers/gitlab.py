from . import base
import json as _json
import urllib.request as _ur
import urllib.error as _ue
import urllib.parse as _up

from src.domains.mgmt import public as _mgmt_pub
UpstreamAPIError = _mgmt_pub.UpstreamAPIError

API_BASE = "https://gitlab.com/api/v4"

# 网关子路径 → GitLab 原生路径（_vcs_url 消费）
PATH_MAP = {"/pulls": "/merge_requests"}


def commit_tree_path(sha: str) -> str:
    return f"/repository/commits/{sha}"


def repo_segment(owner: str, repo: str) -> str:
    return "projects/" + _up.quote(f"{owner}/{repo}", safe="")


def request(method, url, token, body=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    data = _json.dumps(body).encode() if body else None
    req = _ur.Request(url, data=data, headers=headers, method=method)
    try:
        from src.kernel.upstream_http import open_with_policy as _open_policy
        with _open_policy(req, timeout=30) as resp:
            raw = resp.read().decode()
            return _json.loads(raw) if raw.strip() else {}
    except _ue.HTTPError as e:
        raw = e.read().decode(errors="replace")
        raise UpstreamAPIError(method, url, e.code, raw)
    except _ue.URLError as e:
        raise RuntimeError(f"Cannot reach GitLab API: {e.reason}")


def bot_token(repo_key):
    from src.domains.mgmt.public import get_repo_bot_token
    return get_repo_bot_token(repo_key=repo_key) or ""


def user_token(username, user_id):
    from src.api.deps import get_user_token_for
    return get_user_token_for(username, user_id=user_id, provider="gitlab")


_QUERY_STATE = {"open": "opened", "closed": "closed", "all": "all"}
_UPDATE_STATE = {"open": "reopen", "opened": "reopen", "reopen": "reopen",
                 "closed": "close", "close": "close"}


def _drop(v, neutral, native, ctx):
    pass


_RULES = {
    ("issues", "query"): {"state": {"native": "state", "values": _QUERY_STATE}},
    ("issues", "create"): {
        "title": "title",
        "body": "description",
        "assignee": {"native": None, "transform": _drop},
    },
    ("issues", "update"): {
        "labels": "labels",
        "milestone_id": "milestone_id",
        "state": {"native": "state_event", "values": _UPDATE_STATE},
        "body": "description",
        "assignee": {"native": None, "transform": _drop},
    },
    ("pulls", "create"): {
        "title": "title",
        "head": "source_branch",
        "base": "target_branch",
        "body": "description",
        "related_issue_nums": {"native": None, "transform": _drop},
        "auto_close_issues": {"native": None, "transform": _drop},
        # GitLab 建 MR 无 prune_source_branch；其等价能力是 MR 级 remove_source_branch
        # （本改动暂不映射，先丢弃避免脏字段）。
        "prune_source_branch": {"native": None, "transform": _drop},
    },
}


def translate(resource: str, op: str, neutral: dict, ctx: dict) -> dict:
    return base.apply_rules(_RULES.get((resource, op), {}), neutral, ctx)


def query_state(state: str) -> str:
    return _QUERY_STATE.get(state, state)

# PR/MR 网页路径段（前端 PR 详情链接与 QA 门禁链接共用；能力位驱动，业务侧零平台判断）。
PR_WEB_PATH = "merge_requests"


CHECK_RUNS_NATIVE = False
STATUS_NATIVE = False
PR_ISSUE_LINK_NATIVE = False
PR_COMMENT_FLAT_PATH = False
ISSUE_COMMENT_FLAT_PATH = False


# ── 子路径重写（PATH_MAP 只映首段：/pulls→/merge_requests；尾段方言差异在此收口）──
# GitLab 的评论是 notes、MR 变更是 changes；不映会 404（A 链 VcsApiClient 已按 dialect
# 派生，透传面此前没有，导致"同一平台一处通一处不通"）。
import re as _re2

_PATH_REWRITES = (
    (_re2.compile(r"^/issues/([^/]+)/comments$"), r"/issues/\1/notes"),
    (_re2.compile(r"^/issues/([^/]+)/comments/([^/]+)$"), r"/issues/\1/notes/\2"),
    (_re2.compile(r"^/merge_requests/([^/]+)/comments$"), r"/merge_requests/\1/notes"),
    (_re2.compile(r"^/merge_requests/([^/]+)/comments/([^/]+)$"), r"/merge_requests/\1/notes/\2"),
    (_re2.compile(r"^/merge_requests/([^/]+)/files$"), r"/merge_requests/\1/changes"),
)


def rewrite_path(subpath: str) -> str:
    for rx, repl in _PATH_REWRITES:
        if rx.match(subpath or ""):
            return rx.sub(repl, subpath)
    return subpath

# Issue #3580/P4：GitLab 实例（含自建）托管全流程已接入（webhook_dialect=gitlab_v4）。
HOSTING_FULL_FLOW = True



TREE_RECURSIVE = True

_PER_PAGE = 100


def _project_base(api_base: str, owner: str, repo: str) -> str:
    return f"{api_base.rstrip('/')}/projects/{_up.quote(f'{owner}/{repo}', safe='')}"


def tree_url(api_base, owner, repo, ref, recursive=False, page=1, per_page=_PER_PAGE) -> str:
    # Issue #3580 实测：GitLab 不接受 ref=HEAD（404）——空 ref 由网关先解析默认分支
    params = {"ref": ref or "HEAD", "per_page": str(per_page), "page": str(page)}
    if recursive:
        params["recursive"] = "true"
    return _project_base(api_base, owner, repo) + "/repository/tree?" + _up.urlencode(params)


def dir_url(api_base, owner, repo, path, ref, page=1, per_page=_PER_PAGE) -> str:
    params = {"path": path or "", "ref": ref or "HEAD",
              "per_page": str(per_page), "page": str(page)}
    return _project_base(api_base, owner, repo) + "/repository/tree?" + _up.urlencode(params)


def file_url(api_base, owner, repo, path, ref) -> str:
    return (_project_base(api_base, owner, repo) + "/repository/files/"
            + _up.quote(path or "", safe="") + "?" + _up.urlencode({"ref": ref or "HEAD"}))


def normalize_tree(entries) -> list:
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        is_tree = str(e.get("type")) == "tree"
        _path = str(e.get("path") or "")
        out.append({
            "type": "tree" if is_tree else "file",
            "mode": str(e.get("mode") or ("040000" if is_tree else "100644")),
            "path": _path,
            "name": str(e.get("name") or _path.rsplit("/", 1)[-1] or ""),
            "sha": str(e.get("id") or e.get("sha") or ""),
            "size": 0 if is_tree else int(e.get("size") or 0),
        })
    return out


def normalize_file(data, path: str = "") -> dict:
    import base64 as _b64
    if not isinstance(data, dict):
        return data
    content = str(data.get("content") or "")
    if str(data.get("encoding") or "").lower() != "base64":
        content = _b64.b64encode(content.encode()).decode()
    _path = str(data.get("file_path") or path or "")
    return {
        "type": "file",
        "mode": "100644",
        "path": _path,
        "name": str(data.get("file_name") or _path.rsplit("/", 1)[-1] or ""),
        "sha": str(data.get("last_commit_id") or data.get("blob_id")
                   or data.get("content_sha256") or ""),
        "size": int(data.get("size") or 0),
        "content": content,
        "encoding": "base64",
    }


#: 变更类型布尔位 → 网关 status（顺序即优先级，与 git 语义对齐：新增/删除/重命名）

_PULL_FILE_STATUS_FLAGS = (
    ("new_file", "added"),
    ("deleted_file", "deleted"),
    ("renamed_file", "renamed"),
)


def normalize_pull_files_item(change) -> dict:
    if not isinstance(change, dict):
        return {}
    out = dict(change)
    path = out.get("new_path") or out.get("old_path")
    if path and not out.get("filename"):
        out["filename"] = path
    if not out.get("status"):
        for flag, status in _PULL_FILE_STATUS_FLAGS:
            if out.get(flag):
                out["status"] = status
                break
        else:
            out["status"] = "modified"
    return out


def normalize_pull_files(resp):
    if not isinstance(resp, dict) or not isinstance(resp.get("changes"), list):
        return resp
    files = [normalize_pull_files_item(item) for item in resp["changes"]]
    files = [item for item in files if item]
    pagination = resp.get("_pagination")
    pagination = dict(pagination) if isinstance(pagination, dict) else {}
    out = {"files": files, "_pagination": pagination}
    if resp.get("overflow") is True:
        out["truncated"] = True
    else:
        pagination.setdefault("changed_files", len(files))
    return out
