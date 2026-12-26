from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from src.kernel.hook_lookup import pick_hook_id


class GitLabHookError(RuntimeError):

    def __init__(self, method: str, url: str, status_code: int, message: str = ""):
        self.method = method
        self.url = url
        self.status_code = int(status_code)
        self.message = message or ""
        super().__init__(f"GitLab API {method} {url} failed ({self.status_code})")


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
    return urllib.parse.quote(f"{owner}/{repo}", safe="")


def _request(method: str, url: str, token: str = "", body: dict | None = None,
             timeout: int = 30):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["PRIVATE-TOKEN"] = token
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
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
        detail = e.read().decode(errors="replace")[:500]
        raise GitLabHookError(method, url, e.code, detail)
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot reach GitLab API: {e.reason}") from None


def _hooks_url(api_base: str, owner: str, repo: str) -> str:
    return f"{(api_base or '').rstrip('/')}/projects/{project_path(owner, repo)}/hooks"


def find_hook(api_base: str, token: str, owner: str, repo: str, webhook_url: str) -> "int | None":
    if not webhook_url:
        raise RuntimeError("find_hook: webhook_url required")
    page = 1
    while True:
        hooks = _request("GET", f"{_hooks_url(api_base, owner, repo)}?per_page=100&page={page}", token)
        found = pick_hook_id(hooks, lambda h: h.get("url") == webhook_url,
                             label="find_hook", owner=owner, repo=repo)
        if found is not None:
            return found
        if len(hooks) < 100:
            return None
        page += 1


def setup_hook(api_base: str, token: str, owner: str, repo: str, webhook_url: str,
               secret: str) -> int:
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
    secret = str(secret or "").strip()
    if not secret:
        raise GitLabHookError("PUT", _hooks_url(api_base, owner, repo), 0,
                              "webhook secret required (never reuse api_token)")
    body = {"url": webhook_url, "token": secret, **WEBHOOK_EVENTS}
    result = _request("PUT", f"{_hooks_url(api_base, owner, repo)}/{int(hook_id)}", token, body)
    return int((result or {}).get("id", hook_id) or hook_id)


def remove_hook(api_base: str, token: str, owner: str, repo: str, hook_id: int) -> bool:
    url = f"{_hooks_url(api_base, owner, repo)}/{int(hook_id)}"
    try:
        _request("DELETE", url, token)
    except GitLabHookError as e:
        if e.status_code == 404:
            return True
        raise
    return True
