"""GitLab provider 中性翻译（S107/G2：方言层补齐）。

GitLab API v4 与 v5 族的关键偏离（token_resolver 侧 GitLabProvider 已处理
同款形态，本模块保持一致）：
- 仓库资源路径 /projects/{owner}%2F{repo}（URL 编码全路径），非 /repos/...；
- 凭据走 PRIVATE-TOKEN header（卡 api_auth=private_token）；
- 正文语义 body → description；PR = merge_requests（head/base → source/target_branch）；
- 指派人 assignee_id 为 GitLab 用户 id（跨平台不可映射 → drop，不发）。
"""
from . import base
import json as _json
import urllib.request as _ur
import urllib.error as _ue
import urllib.parse as _up

# 上游异常类型走 owner 域 public
from src.domains.mgmt import public as _mgmt_pub
UpstreamAPIError = _mgmt_pub.UpstreamAPIError

API_BASE = "https://gitlab.com/api/v4"

# 网关子路径 → GitLab 原生路径（_vcs_url 消费）
PATH_MAP = {"/pulls": "/merge_requests"}


def repo_segment(owner: str, repo: str) -> str:
    """GitLab 仓库资源段：/projects/{owner}%2F{repo}（全路径 URL 编码）。"""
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
    """显式丢弃（跨平台不可映射字段：assignee_id / related_issues 机制）。"""


_RULES = {
    ("issues", "query"): {"state": {"native": "state", "values": _QUERY_STATE}},
    ("issues", "create"): {
        "title": "title",
        "body": "description",
        # assignee（用户名）跨平台不可映射为 GitLab assignee_id → drop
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


# ── 通道能力位（Issue #3632 后继：checks/status 通道不再按平台名分派）──
# GitLab v4 无 check-runs / combined status 通道 → 显式 404，不打别的平台。
CHECK_RUNS_NATIVE = False
STATUS_NATIVE = False
PR_ISSUE_LINK_NATIVE = False
# PR 评论 id 的路径不是扁平 /pulls/comments/{id}：GitLab 需要 MR 号
# （/merge_requests/{iid}/notes/{id}），故关闭扁平形态。
PR_COMMENT_FLAT_PATH = False
# Issue #3821：issue 评论 update/delete 同样不是扁平 /issues/comments/{id}，
# 需要 issue IID（/issues/{iid}/notes/{id}），故关闭扁平形态并由 rewrite_path 映射。
ISSUE_COMMENT_FLAT_PATH = False


# ── 子路径重写（PATH_MAP 只映首段：/pulls→/merge_requests；尾段方言差异在此收口）──
# GitLab 的评论是 notes、MR 变更是 changes；不映会 404（A 链 VcsApiClient 已按 dialect
# 派生，透传面此前没有，导致"同一平台一处通一处不通"）。
import re as _re2

_PATH_REWRITES = (
    (_re2.compile(r"^/issues/([^/]+)/comments$"), r"/issues/\1/notes"),
    # Issue #3821：issue 评论 update/delete 带号形态 → /issues/{iid}/notes/{id}
    (_re2.compile(r"^/issues/([^/]+)/comments/([^/]+)$"), r"/issues/\1/notes/\2"),
    (_re2.compile(r"^/merge_requests/([^/]+)/comments$"), r"/merge_requests/\1/notes"),
    (_re2.compile(r"^/merge_requests/([^/]+)/comments/([^/]+)$"), r"/merge_requests/\1/notes/\2"),
    (_re2.compile(r"^/merge_requests/([^/]+)/files$"), r"/merge_requests/\1/changes"),
)


def rewrite_path(subpath: str) -> str:
    """把 github 方言子路径改写成 GitLab 资源路径（未命中则原样返回）。"""
    for rx, repl in _PATH_REWRITES:
        if rx.match(subpath or ""):
            return rx.sub(repl, subpath)
    return subpath

# Issue #3580/P4：GitLab 实例（含自建）托管全流程已接入（webhook_dialect=gitlab_v4）。
HOSTING_FULL_FLOW = True


# ===================== 仓库树 / 文件内容（Issue #3580 复审，对齐 PR #1854） =====================
# 网关对上层是「github 契约」：/git/trees/{ref} 与 /contents/{path}。GitLab 方言没有这两个
# 端点——树是 /repository/tree?path=&ref=（且原生支持 recursive=true），文件内容是
# /repository/files/{整路径 URL 编码}?ref=。这里提供「URL 构造 + 返回归一」两组模块钩子，
# 路由层据此零平台分支（无钩子的平台继续走原 /git/trees、/contents 语义）。

TREE_RECURSIVE = True          # /repository/tree?recursive=true 原生支持（返回扁平全路径）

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
    # GitLab files API 要求**整条路径**编码（含 /），不能逐段拼接
    return (_project_base(api_base, owner, repo) + "/repository/files/"
            + _up.quote(path or "", safe="") + "?" + _up.urlencode({"ref": ref or "HEAD"}))


def normalize_tree(entries) -> list:
    """GitLab {id,name,type(tree|blob),path,mode,size} → 网关条目（github 契约）。"""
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
    """GitLab 文件对象 → 网关文件条目（content 统一 base64，与 github contents 同形）。"""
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


# ===================== PR 变更文件列表（Issue #6032：/changes 方言在此收口） =====================
# 网关对上层是 github 契约：/pulls/{n}/files 的响应形态恒为「文件对象列表」，条目带
# filename/status。GitLab 没有 /files——rewrite_path 把 /merge_requests/{n}/files 改写成
# /merge_requests/{n}/changes，其响应是**单次全量、不分页**的变更集：
#   {changes: [{old_path, new_path, new_file, deleted_file, renamed_file, diff}], overflow?}
# 方言字段（new_path/old_path、new_file/deleted_file/renamed_file、overflow）只在本模块出现，
# 路由层据钩子输出做平台无关的形态识别（顶层数组 / {files}）。

#: 变更类型布尔位 → 网关 status（顺序即优先级，与 git 语义对齐：新增/删除/重命名）
_PULL_FILE_STATUS_FLAGS = (
    ("new_file", "added"),
    ("deleted_file", "deleted"),
    ("renamed_file", "renamed"),
)


def normalize_pull_files_item(change) -> dict:
    """单条 change → 网关文件对象：补 ``filename``/``status``（已有则不覆盖）。

    ``diff`` 文本原样保留——收敛到 ``.patch.diff`` 是路由层对全部平台共用的归一，
    不在此重复实现（#6022 零重复归一逻辑）。
    """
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
    """GitLab ``/merge_requests/{iid}/changes`` 响应 → 网关中性形态
    ``{files: [...], _pagination: {...}}``（可选顶层 ``truncated: True``）。

    - ``changes[]`` → ``files[]``（条目经 :func:`normalize_pull_files_item` 方言归一）；
    - ``/changes`` 单次即全量：未 overflow 时 ``_pagination.changed_files`` = 条数
      （上游自带 ``_pagination`` 时以其为准，额外键保留）；
    - ``overflow: true`` → 上游按上限截断变更集：条数不是总数，故只标 ``truncated: True``
      且**不写** ``changed_files``；调用方的条数统计与逐文件汇总都必须显式 null。

    非 ``changes`` 形态（错误包络 / 顶层数组 / 非 dict）原样返回，由路由层形态识别
    兜底（未知形态 → 显式 null，不退化成「0 变更」）。
    """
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
