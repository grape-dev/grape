"""Issue #5407：仓库改名后上游 301/302/307/308 跟随一次并重放、规范名回写与 REPO_* 同步。

RED→GREEN 覆盖：
- 上游收口层跟随一次且原样重放（method/body/头），同源带 token、异域不外带；
- 303 写请求不重放（RFC 7231 §6.4.4），仅 GET/HEAD 跟随；308/PATCH 覆盖；
- 仅跟随一次（第二次 3xx 不跟随，防循环）；
- GitLab 方言「带 token 不跟随」零回归；
- repo_manager 从 Location 落点解析规范 owner/repo（含 /repositories/{id} 落点）；
- 无法跟随（无 Location / 跨域）返回可操作错误，不出现裸 "HTTP Error 307"；
- executor 注入 REPO_* 优先取规范名（REPO_KEY 不被改写，避免凭据查找落空）；
- 改名 webhook 主动刷新（缓存 + 托管登记迁移）。

所有网络路径都用 127.0.0.1 临时 HTTP 服务，不依赖公网。
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.kernel import repo_rename, upstream_http


# ---------- 临时 HTTP 服务（本地环回，不发公网） ----------


class _Recorder:
    """记录服务端收到的请求（method / path / body / Authorization）。"""

    def __init__(self):
        self.hits: list[dict] = []

    def last(self) -> dict:
        return self.hits[-1] if self.hits else {}


def _make_server(routes_factory):
    """启动一台本地服务；routes_factory(server, recorder) 返回 handler 类。"""
    recorder = _Recorder()
    handler_cls = routes_factory(recorder)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, recorder, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture()
def echo_server():
    """一台服务：/old/repo/... 307 → /repositories/{id}/...；/repos/new/... 307 → 新名路径。

    同时覆盖：
    - 307 POST 跟随并原样重放（method/body/Authorization 在落点服务端可读）；
    - /repositories/{id} 落点（id 回查 full_name）；
    - 无 Location 的 3xx 与二次 3xx（不跟随）。
    """

    def factory(recorder):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D102 - 安静
                pass

            def _record(self, body: bytes):
                recorder.hits.append({
                    "method": self.command,
                    "path": self.path,
                    "body": body.decode("utf-8", "replace"),
                    "authorization": self.headers.get("Authorization", ""),
                })

            def _send(self, code: int, payload: dict | None = None, location: str = ""):
                raw = json.dumps(payload or {}).encode()
                self.send_response(code)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _handle(self):
                body = self._read_body()
                self._record(body)
                path = self.path
                if path.startswith("/repos/Sinkear/FlowLoop/issues/1/comments"):
                    # 仓库改名：307 指向 github 的 id 形式落点
                    self._send(307, {}, location=f"/repositories/1445031888/issues/1/comments")
                    return
                if path.startswith("/repositories/1445031888/issues/1/comments"):
                    self._send(201, {"id": 1, "body": body.decode("utf-8", "replace")})
                    return
                if path == "/repositories/1445031888":
                    self._send(200, {"id": 1445031888, "full_name": "Sinkear/WorkLoop",
                                     "name": "WorkLoop", "owner": {"login": "Sinkear"}})
                    return
                if path.startswith("/repos/Sinkear/OldRepo/issues/2/comments"):
                    self._send(301, {}, location="/repos/Sinkear/NewRepo/issues/2/comments")
                    return
                if path.startswith("/repos/Sinkear/NewRepo/issues/2/comments"):
                    self._send(201, {"id": 2})
                    return
                if path.startswith("/redirect/loop/start"):
                    self._send(307, {}, location="/redirect/loop/second")
                    return
                if path.startswith("/redirect/loop/second"):
                    self._send(307, {}, location="/redirect/loop/third")
                    return
                if path.startswith("/redirect/see-other"):
                    # 303：原请求已被上游处理，写请求不得重放（RFC 7231 §6.4.4）
                    self._send(303, {}, location="/sink/after303")
                    return
                if path.startswith("/sink/after303"):
                    self._send(200, {"ok": True})
                    return
                if path.startswith("/redirect/perm-308"):
                    self._send(308, {}, location="/sink/after308")
                    return
                if path.startswith("/sink/after308"):
                    self._send(200, {"ok": True})
                    return
                if path.startswith("/redirect/nolocation"):
                    # 3xx 无 Location：不可跟随
                    self._send(307, {"message": "moved"})
                    return
                if path.startswith("/redirect/cross"):
                    # 跨域重定向：目标 origin 由查询参数给（测试内注入另一台服务地址）
                    from urllib.parse import parse_qs, urlsplit

                    _to = (parse_qs(urlsplit(path).query).get("to") or [""])[0]
                    self._send(307, {}, location=_to)
                    return
                if path.startswith("/plain"):
                    self._send(200, {"ok": True})
                    return
                self._send(404, {"message": "not found"})

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_PATCH = _handle
            do_DELETE = _handle

        return Handler

    server, recorder, thread = _make_server(factory)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, recorder
    finally:
        _stop(server, thread)


@pytest.fixture()
def other_origin_server():
    """另一台服务（不同端口 = 不同 origin），用于跨域重定向不跟随。"""

    def factory(recorder):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D102
                pass

            def _handle(self):
                recorder.hits.append({"method": self.command, "path": self.path,
                                      "authorization": self.headers.get("Authorization", "")})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = _handle
            do_POST = _handle

        return Handler

    server, recorder, thread = _make_server(factory)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, recorder
    finally:
        _stop(server, thread)


@pytest.fixture(autouse=True)
def _reset_rename_cache():
    repo_rename.reset()
    upstream_http.reset_cache()
    yield
    repo_rename.reset()
    upstream_http.reset_cache()


def _post(url: str, body: dict, token: str = "t0ken") -> tuple[dict, str]:
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with upstream_http.open_with_policy(req, timeout=10) as resp:
        return json.loads(resp.read().decode()), resp.geturl()


def _request(method: str, url: str, body: "dict | None" = None,
             token: str = "t0ken") -> tuple[dict, str]:
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with upstream_http.open_with_policy(req, timeout=10) as resp:
        return json.loads(resp.read().decode()), resp.geturl()


# ---------- 上游收口层：跟随一次 + 重放同一请求 ----------


def test_follow_once_replays_post_with_body_and_same_origin_token(echo_server):
    """T1：同源 307 POST 跟随一次，method/body/头原样重放，token 仍带。"""
    base, recorder = echo_server
    payload, final_url = _post(f"{base}/repos/Sinkear/FlowLoop/issues/1/comments",
                               {"body": "hello"})
    assert payload["id"] == 1
    assert final_url.endswith("/repositories/1445031888/issues/1/comments")
    # 落点服务端确实收到 POST + 原 body + 同源 Authorization
    landed = recorder.last()
    assert landed["method"] == "POST"
    assert json.loads(landed["body"]) == {"body": "hello"}
    assert landed["authorization"] == "Bearer t0ken"


def test_follow_only_once_second_redirect_is_not_followed(echo_server):
    """T2：第二次 3xx 不跟随（防循环），以 HTTPError 上抛。"""
    base, _recorder = echo_server
    with pytest.raises(urllib.error.HTTPError) as ei:
        _post(f"{base}/redirect/loop/start", {"a": 1})
    assert ei.value.code == 307


def test_301_post_keeps_method_and_body(echo_server):
    """T5：301 POST 也原样重放（不被 urllib 降级成 GET、不丢 body）。"""
    base, recorder = echo_server
    payload, final_url = _post(f"{base}/repos/Sinkear/OldRepo/issues/2/comments", {"n": 2})
    assert payload["id"] == 2
    assert final_url.endswith("/repos/Sinkear/NewRepo/issues/2/comments")
    assert recorder.last()["method"] == "POST"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_303_write_request_is_not_replayed(echo_server, method):
    """T5b：303 表示原请求已被上游处理（RFC 7231 §6.4.4），写请求不得重放。

    重放 POST/PUT/PATCH/DELETE = 二次提交写操作，故落点必须零请求、以 HTTPError 303 上抛。
    """
    base, recorder = echo_server
    with pytest.raises(urllib.error.HTTPError) as ei:
        _request(method, f"{base}/redirect/see-other", {"x": 1})
    assert ei.value.code == 303
    assert not [h for h in recorder.hits if h["path"].startswith("/sink/after303")], \
        f"{method} 被重放到 303 落点（重复提交）: {recorder.hits}"


def test_303_get_is_followed_without_body(echo_server):
    """T5c：GET 的 303 按原方法跟随一次（无 body，不构成二次写）。"""
    base, recorder = echo_server
    payload, final_url = _request("GET", f"{base}/redirect/see-other")
    assert payload == {"ok": True}
    assert final_url.endswith("/sink/after303")
    assert recorder.last()["method"] == "GET"
    assert recorder.last()["body"] == ""


@pytest.mark.skipif(sys.version_info < (3, 11),
                    reason="stdlib HTTPRedirectHandler.http_error_308 于 Python 3.11 引入")
def test_308_post_keeps_method_and_body(echo_server):
    """T5d：308 POST 与 307 同口径——重放同一 method/body（3.11+ 才派发到 redirect_request）。"""
    base, recorder = echo_server
    payload, final_url = _request("POST", f"{base}/redirect/perm-308", {"n": 308})
    assert payload == {"ok": True}
    assert final_url.endswith("/sink/after308")
    assert recorder.last()["method"] == "POST"
    assert json.loads(recorder.last()["body"]) == {"n": 308}


def test_307_patch_is_replayed_with_method_and_body(echo_server):
    """T5e：PATCH 走同一代码路径——307 后仍是 PATCH + 原 body（此前无用例）。"""
    base, recorder = echo_server
    payload, final_url = _request(
        "PATCH", f"{base}/repos/Sinkear/FlowLoop/issues/1/comments", {"body": "edit"})
    assert payload["id"] == 1
    assert final_url.endswith("/repositories/1445031888/issues/1/comments")
    assert recorder.last()["method"] == "PATCH"
    assert json.loads(recorder.last()["body"]) == {"body": "edit"}


def test_cross_origin_redirect_is_not_followed(echo_server, other_origin_server):
    """T3：跨域 3xx 不跟随（Out of Scope），落点服务端零请求、token 不外带。"""
    other_base, other_recorder = other_origin_server
    headers = {"Authorization": "Bearer t0ken", "Content-Type": "application/json"}
    req = urllib.request.Request(f"{other_base}/plain", headers=headers, method="POST",
                                 data=b"{}")
    # 直接构造跨域重定向：handler 层面判定（不经过网络）
    handler = upstream_http._FollowOnceRedirect()
    assert handler.redirect_request(
        req, None, 307, "", {}, f"http://127.0.0.1:1/elsewhere") is None
    assert other_recorder.hits == []


def test_follow_once_handler_second_hop_returns_none(echo_server):
    """T2（单点）：hop 标记已为 1 的请求再次遇到 3xx → 返回 None（不跟随）。"""
    base, _recorder = echo_server
    req = urllib.request.Request(f"{base}/redirect/loop/second",
                                 headers={"Authorization": "Bearer t0ken"},
                                 method="POST", data=b"{}")
    req._grape_redirect_hops = 1
    assert upstream_http._FollowOnceRedirect().redirect_request(
        req, None, 307, "", {}, f"{base}/redirect/loop/third") is None


def test_strip_credentials_only_for_cross_origin():
    """T3：异域剥离 Authorization/PRIVATE-TOKEN/Cookie，同源原样保留。"""
    headers = {"Authorization": "Bearer x", "PRIVATE-TOKEN": "y",
               "Cookie": "z", "Accept": "application/json"}
    same = upstream_http.strip_credentials(headers, cross_origin=False)
    assert same == headers
    cross = upstream_http.strip_credentials(headers, cross_origin=True)
    assert "Authorization" not in cross and "PRIVATE-TOKEN" not in cross
    assert "Cookie" not in cross
    assert cross["Accept"] == "application/json"


def test_same_origin_normalizes_default_ports():
    """T3（同源判定）：默认端口归一，scheme/host/port 任一不同即异域。"""
    assert upstream_http.same_origin("https://api.github.com/a", "https://api.github.com/b")
    assert upstream_http.same_origin("https://api.github.com:443/a", "https://api.github.com/b")
    assert not upstream_http.same_origin("https://api.github.com/a", "https://evil.com/a")
    assert not upstream_http.same_origin("http://x/a", "https://x/a")
    assert not upstream_http.same_origin("https://x:443/a", "https://x:8443/a")


def test_gitlab_dialect_policy_keeps_no_follow(monkeypatch):
    """T4：GitLab 方言「带 token 不跟随」策略零回归。"""

    class _Card:
        api_base = "https://gl.corp/api/v4"
        dialect = "gitlab"
        ca_bundle = ""

    monkeypatch.setattr("src.kernel.ports.vcs_cards.list_vcs_platforms",
                        lambda: ["gitlab-corp"])
    monkeypatch.setattr("src.kernel.ports.vcs_cards.get_platform_card", lambda p: _Card())
    upstream_http.reset_cache()
    _ca, follow = upstream_http.policy_for("https://gl.corp/api/v4/projects/a%2Fb/issues")
    assert follow is False
    assert upstream_http._NoRedirect().redirect_request(
        None, None, 307, "", {}, "https://gl.corp/api/v4/x") is None  # type: ignore[arg-type]


# ---------- repo_manager：307/308 重放 + Location 落点解析规范 owner/repo ----------


def test_github_req_follows_307_and_records_rename_by_repo_id(echo_server):
    """T6：旧名 POST 跟随 307 成功；/repositories/{id} 落点按 id 回查并写入旧名→新名映射。"""
    from src.domains.mgmt.user import repo_manager

    base, recorder = echo_server
    data, _headers = repo_manager._github_req_with_headers(
        "POST", f"{base}/repos/Sinkear/FlowLoop/issues/1/comments",
        token="t0ken", body={"body": "hi"})
    assert data["id"] == 1
    landed = [h for h in recorder.hits
              if h["method"] == "POST" and "/repositories/1445031888/issues/1/comments" in h["path"]]
    assert landed, f"落点未收到重放请求: {recorder.hits}"
    assert json.loads(landed[-1]["body"]) == {"body": "hi"}
    assert landed[-1]["authorization"] == "Bearer t0ken"
    # id 主键缓存：旧名可查到新名，id 可查到新名
    assert repo_rename.canonical_full_name("github", "Sinkear/FlowLoop") == "Sinkear/WorkLoop"
    assert repo_rename.full_name_for_id("github", "1445031888") == "Sinkear/WorkLoop"


def test_github_req_parses_new_name_from_location_directly(echo_server):
    """T7：Location 形如 /repos/{new_owner}/{new_repo}/… → 直接解析新名入缓存。"""
    from src.domains.mgmt.user import repo_manager

    base, _recorder = echo_server
    data, _headers = repo_manager._github_req_with_headers(
        "POST", f"{base}/repos/Sinkear/OldRepo/issues/2/comments",
        token="t0ken", body={"body": "x"})
    assert data["id"] == 2
    assert repo_rename.canonical_full_name("github", "Sinkear/OldRepo") == "Sinkear/NewRepo"


def test_github_req_no_location_gives_actionable_error(echo_server):
    """T8：3xx 无 Location → 可操作错误，str() 不出现裸 'HTTP Error 307'。"""
    from src.domains.mgmt.user import repo_manager

    base, _recorder = echo_server
    with pytest.raises(repo_manager.UpstreamAPIError) as ei:
        repo_manager._github_req_with_headers(
            "POST", f"{base}/redirect/nolocation", token="t0ken", body={"body": "x"})
    err = ei.value
    assert err.status_code == 307
    assert "仓库可能已改名" in err.message
    assert "HTTP Error 307" not in str(err)


def test_github_req_cross_origin_redirect_gives_actionable_error(echo_server,
                                                               other_origin_server):
    """T9：跨域 Location 不跟随 → 可操作错误；异域服务端零请求（token 不外带）。"""
    from urllib.parse import quote

    from src.domains.mgmt.user import repo_manager

    base, _recorder = echo_server
    other_base, other_recorder = other_origin_server
    target = f"{other_base}/steal"
    with pytest.raises(repo_manager.UpstreamAPIError) as ei:
        repo_manager._github_req_with_headers(
            "POST", f"{base}/redirect/cross?to={quote(target, safe='')}",
            token="t0ken", body={"body": "x"})
    assert ei.value.status_code == 307
    assert "仓库可能已改名" in ei.value.message
    assert other_recorder.hits == [], "跨域落点不得被请求（token 不外带）"


# ---------- repo_rename：id 主键缓存 ----------


def test_repo_rename_cache_semantics():
    """缓存语义：未知返空串、id 与旧名双向可查、repo_key 规范化、reset 清空。"""
    repo_rename.remember_rename("github", "1445031888", "Sinkear/FlowLoop", "Sinkear/WorkLoop")
    assert repo_rename.canonical_full_name("github", "sinkear/flowloop") == "Sinkear/WorkLoop"
    assert repo_rename.full_name_for_id("github", 1445031888) == "Sinkear/WorkLoop"
    assert repo_rename.canonical_repo_key("github:Sinkear/FlowLoop") == \
        "github:Sinkear/WorkLoop"
    # 未知：返空串（调用方据此判断「确有映射」，不把原名误当新名）
    assert repo_rename.canonical_full_name("github", "Sinkear/WorkLoop") == ""
    assert repo_rename.canonical_full_name("gitcode", "Sinkear/FlowLoop") == ""
    assert repo_rename.canonical_repo_key("chat:abc") == ""
    repo_rename.reset()
    assert repo_rename.canonical_full_name("github", "Sinkear/FlowLoop") == ""


# ---------- executor：REPO_* 规范名派生与回写 ----------


def test_executor_injects_canonical_repo_identity():
    """T10：缓存命中后 REPO_* 为新名；REPO_KEY 保持平台登记值（凭据查找不落空）。"""
    from src.domains.runtime.agents import executor

    repo_rename.remember_rename("github", "1445031888", "Sinkear/FlowLoop", "Sinkear/WorkLoop")
    env = {
        "REPO_FULL_NAME": "Sinkear/FlowLoop",
        "REPO_OWNER": "Sinkear",
        "REPO_NAME": "FlowLoop",
        "REPO_KEY": "github:Sinkear/FlowLoop",
    }
    executor._fill_repo_identity_env(env, repo_key="github:Sinkear/FlowLoop")
    assert env["REPO_FULL_NAME"] == "Sinkear/WorkLoop"
    assert env["REPO_OWNER"] == "Sinkear"
    assert env["REPO_NAME"] == "WorkLoop"
    assert env["REPO_KEY"] == "github:Sinkear/FlowLoop"


def test_executor_keeps_identity_without_rename_mapping():
    """无映射时 REPO_* 原样（零回归）。"""
    from src.domains.runtime.agents import executor

    env = {"REPO_FULL_NAME": "Sinkear/WorkLoop", "REPO_OWNER": "Sinkear",
           "REPO_NAME": "WorkLoop", "REPO_KEY": "github:Sinkear/WorkLoop"}
    executor._fill_repo_identity_env(env, repo_key="github:Sinkear/WorkLoop")
    assert env["REPO_NAME"] == "WorkLoop"


# ---------- git-credential：改名后新旧 URL 行为一致 ----------


def test_git_credential_old_name_falls_back_to_canonical(monkeypatch):
    """T12：改名迁移后旧 URL 换券回落到规范名（否则旧名 424、新名 200 不一致）。"""
    from src.domains.mgmt.routes import repos as mgmt_repos
    import src.domains.mgmt.user.db as udb

    repo_rename.remember_rename("github", "1445031888", "Sinkear/FlowLoop", "Sinkear/WorkLoop")
    seen = []

    def _get_github_token(repo_key=""):
        seen.append(repo_key)
        return "ghp_new" if repo_key == "github:Sinkear/WorkLoop" else ""

    monkeypatch.setattr(udb, "get_github_token", _get_github_token)
    user = {"auth_type": "session_token", "id": "0", "username": "",
            "agent_type": "coding", "repo_key": "github:Sinkear/FlowLoop"}
    tok = mgmt_repos._repo_platform_token("Sinkear", "FlowLoop", user, "github")
    assert tok == "ghp_new"
    assert seen == ["github:Sinkear/FlowLoop", "github:Sinkear/WorkLoop"]


def test_git_credential_without_mapping_never_retries(monkeypatch):
    """T12（零回归）：无改名映射时不做回落重试，行为与改造前一致。"""
    from src.domains.mgmt.routes import repos as mgmt_repos
    import src.domains.mgmt.user.db as udb

    seen = []

    def _get_github_token(repo_key=""):
        seen.append(repo_key)
        return "ghp_old"

    monkeypatch.setattr(udb, "get_github_token", _get_github_token)
    user = {"auth_type": "session_token", "id": "0", "username": "",
            "agent_type": "coding", "repo_key": "github:Sinkear/FlowLoop"}
    tok = mgmt_repos._repo_platform_token("Sinkear", "FlowLoop", user, "github")
    assert tok == "ghp_old"
    assert seen == ["github:Sinkear/FlowLoop"]


# ---------- webhook：改名主动刷新 ----------


def test_is_repo_rename_event_detection():
    """T11（识别）：repository + action=renamed 命中；其它事件不误判。"""
    from src.domains.runtime.routes import webhook as wh

    assert wh._is_repo_rename_event("repository", {"action": "renamed"})
    assert wh._is_repo_rename_event("repo.updated", {"action": "renamed"})
    assert not wh._is_repo_rename_event("repository", {"action": "deleted"})
    assert not wh._is_repo_rename_event("push", {"action": "renamed"})
    assert not wh._is_repo_rename_event("repository", {})


def test_handle_repo_renamed_refreshes_cache_and_managed_repo(monkeypatch):
    """T11：改名 webhook 写 id 主键缓存并迁移托管登记（迁移打桩，不触库）。"""
    from src.domains.runtime.routes import webhook as wh

    calls = []
    monkeypatch.setattr(
        "src.kernel.repo_migrate.migrate_repo_key",
        lambda repo_key, new_owner, new_repo, operator_id=0: calls.append(
            (repo_key, new_owner, new_repo)) or {"tables": 1})

    payload = {
        "action": "renamed",
        "repository": {"id": 1445031888, "full_name": "Sinkear/WorkLoop",
                       "name": "WorkLoop", "owner": {"login": "Sinkear"}},
        "changes": {"repository": {"name": {"from": "FlowLoop"}}},
    }
    result = wh._handle_repo_renamed(payload, "github")
    assert result["status"] == "repo_renamed"
    assert repo_rename.canonical_full_name("github", "Sinkear/FlowLoop") == "Sinkear/WorkLoop"
    assert calls == [("github:Sinkear/FlowLoop", "Sinkear", "WorkLoop")]


def test_handle_repo_renamed_without_old_name_does_not_guess(monkeypatch):
    """T11（不猜）：缺 changes.repository.name.from 时不迁移（避免误改写别的仓库）。"""
    from src.domains.runtime.routes import webhook as wh

    calls = []
    monkeypatch.setattr(
        "src.kernel.repo_migrate.migrate_repo_key",
        lambda *a, **kw: calls.append(a) or {"tables": 1})
    payload = {"action": "renamed",
               "repository": {"id": 1, "full_name": "o/new", "name": "new",
                              "owner": {"login": "o"}}}
    result = wh._handle_repo_renamed(payload, "github")
    assert result["status"] == "repo_renamed_skipped"
    assert calls == []


def test_handle_repo_renamed_migrate_failure_does_not_advertise_new_name(monkeypatch):
    """T11（降级，复审 F4）：迁移失败不写缓存——不留「新名注入 + 旧登记」并存窗口。

    改名事实已由上游 webhook 声明，但登记未迁移时对外仍用旧名：下一次旧名请求由
    上游 3xx 跟随路径继续自愈，且 webhook 照常 200、不阻断事件入库。
    """
    from src.domains.runtime.routes import webhook as wh

    def _boom(*a, **kw):
        raise RuntimeError("migrate failed")

    monkeypatch.setattr("src.kernel.repo_migrate.migrate_repo_key", _boom)
    payload = {"action": "renamed",
               "repository": {"id": 1445031888, "full_name": "Sinkear/WorkLoop",
                              "name": "WorkLoop", "owner": {"login": "Sinkear"}},
               "changes": {"repository": {"name": {"from": "FlowLoop"}}}}
    result = wh._handle_repo_renamed(payload, "github")
    assert result["status"] == "rename_refresh_failed"
    assert repo_rename.canonical_full_name("github", "Sinkear/FlowLoop") == "", \
        "迁移失败时不得对外宣告新名（避免与旧登记并存）"