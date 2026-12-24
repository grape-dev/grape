"""GitLab v4 webhook 钩子三件套（唯一实现源）。

Issue #3580 复审：托管流程（mgmt 域 repo_manager）与 provider（kernel 层
GitLabProvider）此前各自实现了一遍 GitLab hooks 调用，两版在事件位、密钥
语义、404 处理上出现分叉（其中一版把 PAT 当 webhook 密钥）。本模块是唯一
实现：两侧都只做薄委托。

约定：
- `token` 一律 PRIVATE-TOKEN 头；`api_base` 由调用方从平台卡派生（支持自建实例）；
- 只接受 https api_base（由平台卡校验保证），超时 30s，错误只带状态码不回声凭据；
- webhook 的 `token` 只能是共享密钥（调用方保证），本模块不做任何 token 回落。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from src.kernel.hook_lookup import pick_hook_id


class GitLabHookError(RuntimeError):
    """GitLab hooks 调用失败（携带 status_code；str() 含 "(<code>)" 以兼容既有解析）。"""

    def __init__(self, method: str, url: str, status_code: int, message: str = ""):
        self.method = method
        self.url = url
        self.status_code = int(status_code)
        self.message = message or ""
        super().__init__(f"GitLab API {method} {url} failed ({self.status_code})")


#: 托管 webhook 需要的事件位（与 GitLab hooks API 原生字段一致）
WEBHOOK_EVENTS = {
    "push_events": True,
    "tag_push_events": True,
    "issues_events": True,
    "note_events": True,
    "merge_requests_events": True,
    "pipeline_events": True,
    "wiki_page_events": True,
    "releases_events": True,
}


def project_path(owner: str, repo: str) -> str:
    """GitLab 项目标识：owner/repo 全路径 URL 编码（多级组原样保留）。"""
    return urllib.parse.quote(f"{owner}/{repo}", safe="")


def _request(method: str, url: str, token: str = "", body: dict | None = None,
             timeout: int = 30):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # A13（架构守护 F1）：urllib 出站不产生 client span（otel 只 hook requests/httpx），
    # GitLab 仓的 hooks 调用此前在 Tempo 上完全不可见 —— 失败对账因此查不到链路。
    # 这里是 GitLab HTTP 的唯一入口，插一次覆盖全部调用点；token 在 header，不进 span；
    # span 只带 host+path（不含 query 凭据）。
    _parsed = urllib.parse.urlparse(url)
    _span_target = "%s%s" % (_parsed.netloc or "", _parsed.path or "")
    from src.kernel.otel import external_call_span

    try:
        with external_call_span("vcs", _span_target,
                                {"vcs.method": method, "vcs.path": _span_target,
                                 "vcs.provider": "gitlab"}):
            _pol = __import__("src.kernel.upstream_http", fromlist=["open_with_policy"])
            with _pol.open_with_policy(req, timeout=timeout) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        # 不回显请求头/凭据：只带状态码与截断后的响应体
        detail = e.read().decode(errors="replace")[:500]
        raise GitLabHookError(method, url, e.code, detail)
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot reach GitLab API: {e.reason}") from None


def _hooks_url(api_base: str, owner: str, repo: str) -> str:
    return f"{(api_base or '').rstrip('/')}/projects/{project_path(owner, repo)}/hooks"


def find_hook(api_base: str, token: str, owner: str, repo: str, webhook_url: str) -> "int | None":
    """查已有同 URL 的 hook id（分页取全）；确认无匹配返回 None，无法判定则抛错。

    契约：返回 id = 命中；None = 已读完分页且确认无匹配（空列表同样是尚无 hook 的
    常态）；请求失败或非列表响应一律抛出（权限不足由 GitLab 以 401/403 返回，不会
    折成空列表），调用方不得当作「确认不存在」。
    """
    if not webhook_url:
        raise RuntimeError("find_hook: webhook_url required")
    page = 1
    while True:
        hooks = _request("GET", f"{_hooks_url(api_base, owner, repo)}?per_page=100&page={page}", token)
        # Issue #7632 CS1-14：三态解析共用 kernel 单点（非列表/缺 id 抛错，无匹配 None）。
        found = pick_hook_id(hooks, lambda h: h.get("url") == webhook_url,
                             label="find_hook", owner=owner, repo=repo)
        if found is not None:
            return found
        if len(hooks) < 100:
            return None
        page += 1


def setup_hook(api_base: str, token: str, owner: str, repo: str, webhook_url: str,
               secret: str) -> int:
    """建钩；`secret` 必填且**不得**复用 API token（GitLab 只有共享密钥语义）。"""
    secret = str(secret or "").strip()
    if not secret:
        raise GitLabHookError("POST", _hooks_url(api_base, owner, repo), 0,
                              "webhook secret required (never reuse api_token)")
    body = {"url": webhook_url, "token": secret, **WEBHOOK_EVENTS}
    result = _request("POST", _hooks_url(api_base, owner, repo), token, body)
    hook_id = int((result or {}).get("id", 0) or 0)
    if not hook_id:
        raise RuntimeError(
            f"Created GitLab webhook but got no id: {json.dumps(result, ensure_ascii=False)[:200]}")
    return hook_id


def update_hook_secret(api_base: str, token: str, owner: str, repo: str, hook_id: int,
                       webhook_url: str, secret: str) -> int:
    """原地更新已有钩子（改 URL/密钥/事件位），不先删（避免窗口期丢投递）。"""
    secret = str(secret or "").strip()
    if not secret:
        raise GitLabHookError("PUT", _hooks_url(api_base, owner, repo), 0,
                              "webhook secret required (never reuse api_token)")
    body = {"url": webhook_url, "token": secret, **WEBHOOK_EVENTS}
    result = _request("PUT", f"{_hooks_url(api_base, owner, repo)}/{int(hook_id)}", token, body)
    return int((result or {}).get("id", hook_id) or hook_id)


def remove_hook(api_base: str, token: str, owner: str, repo: str, hook_id: int) -> bool:
    """删钩；上游 404 视为幂等成功。"""
    url = f"{_hooks_url(api_base, owner, repo)}/{int(hook_id)}"
    try:
        _request("DELETE", url, token)
    except GitLabHookError as e:
        if e.status_code == 404:
            return True
        raise
    return True
