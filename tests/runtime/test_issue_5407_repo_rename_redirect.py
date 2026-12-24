from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.kernel import repo_rename, upstream_http




class _Recorder:

    def __init__(self):
        self.hits: list[dict] = []

    def last(self) -> dict:
        return self.hits[-1] if self.hits else {}


def _make_server(routes_factory):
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

    def factory(recorder):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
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
                    self._send(307, {"message": "moved"})
                    return
                if path.startswith("/redirect/cross"):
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

    def factory(recorder):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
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




def test_follow_once_replays_post_with_body_and_same_origin_token(echo_server):
    base, recorder = echo_server
    payload, final_url = _post(f"{base}/repos/Sinkear/FlowLoop/issues/1/comments",
                               {"body": "hello"})
    assert payload["id"] == 1
    assert final_url.endswith("/repositories/1445031888/issues/1/comments")
    landed = recorder.last()
    assert landed["method"] == "POST"
    assert json.loads(landed["body"]) == {"body": "hello"}
    assert landed["authorization"] == "Bearer t0ken"


def test_follow_only_once_second_redirect_is_not_followed(echo_server):
    base, _recorder = echo_server
    with pytest.raises(urllib.error.HTTPError) as ei:
        _post(f"{base}/redirect/loop/start", {"a": 1})
    assert ei.value.code == 307


def test_301_post_keeps_method_and_body(echo_server):
    base, recorder = echo_server
    payload, final_url = _post(f"{base}/repos/Sinkear/OldRepo/issues/2/comments", {"n": 2})
    assert payload["id"] == 2
    assert final_url.endswith("/repos/Sinkear/NewRepo/issues/2/comments")
    assert recorder.last()["method"] == "POST"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_303_write_request_is_not_replayed(echo_server, method):
    base, recorder = echo_server
    with pytest.raises(urllib.error.HTTPError) as ei:
        _request(method, f"{base}/redirect/see-other", {"x": 1})
    assert ei.value.code == 303
    assert not [h for h in recorder.hits if h["path"].startswith("/sink/after303")], \
        f"{method} 被重放到 303 落点（重复提交）: {recorder.hits}"


def test_303_get_is_followed_without_body(echo_server):
    base, recorder = echo_server
    payload, final_url = _request("GET", f"{base}/redirect/see-other")
    assert payload == {"ok": True}
    assert final_url.endswith("/sink/after303")
    assert recorder.last()["method"] == "GET"
    assert recorder.last()["body"] == ""


@pytest.mark.skipif(sys.version_info < (3, 11),
                    reason="stdlib HTTPRedirectHandler.http_error_308 于 Python 3.11 引入")
def test_308_post_keeps_method_and_body(echo_server):
    base, recorder = echo_server
    payload, final_url = _request("POST", f"{base}/redirect/perm-308", {"n": 308})
    assert payload == {"ok": True}
    assert final_url.endswith("/sink/after308")
    assert recorder.last()["method"] == "POST"
    assert json.loads(recorder.last()["body"]) == {"n": 308}


def test_307_patch_is_replayed_with_method_and_body(echo_server):
    base, recorder = echo_server
    payload, final_url = _request(
        "PATCH", f"{base}/repos/Sinkear/FlowLoop/issues/1/comments", {"body": "edit"})
    assert payload["id"] == 1
    assert final_url.endswith("/repositories/1445031888/issues/1/comments")
    assert recorder.last()["method"] == "PATCH"
    assert json.loads(recorder.last()["body"]) == {"body": "edit"}


def test_cross_origin_redirect_is_not_followed(echo_server, other_origin_server):
    other_base, other_recorder = other_origin_server
    headers = {"Authorization": "Bearer t0ken", "Content-Type": "application/json"}
    req = urllib.request.Request(f"{other_base}/plain", headers=headers, method="POST",
                                 data=b"{}")
    handler = upstream_http._FollowOnceRedirect()
    assert handler.redirect_request(
        req, None, 307, "", {}, f"http://127.0.0.1:1/elsewhere") is None
    assert other_recorder.hits == []


def test_follow_once_handler_second_hop_returns_none(echo_server):
    base, _recorder = echo_server
    req = urllib.request.Request(f"{base}/redirect/loop/second",
                                 headers={"Authorization": "Bearer t0ken"},
                                 method="POST", data=b"{}")
    req._grape_redirect_hops = 1
    assert upstream_http._FollowOnceRedirect().redirect_request(
        req, None, 307, "", {}, f"{base}/redirect/loop/third") is None


def test_strip_credentials_only_for_cross_origin():
    headers = {"Authorization": "Bearer x", "PRIVATE-TOKEN": "y",
               "Cookie": "z", "Accept": "application/json"}
    same = upstream_http.strip_credentials(headers, cross_origin=False)
    assert same == headers
    cross = upstream_http.strip_credentials(headers, cross_origin=True)
    assert "Authorization" not in cross and "PRIVATE-TOKEN" not in cross
    assert "Cookie" not in cross
    assert cross["Accept"] == "application/json"


def test_same_origin_normalizes_default_ports():
    assert upstream_http.same_origin("https://api.github.com/a", "https://api.github.com/b")
    assert upstream_http.same_origin("https://api.github.com:443/a", "https://api.github.com/b")
    assert not upstream_http.same_origin("https://api.github.com/a", "https://evil.com/a")
    assert not upstream_http.same_origin("http://x/a", "https://x/a")
    assert not upstream_http.same_origin("https://x:443/a", "https://x:8443/a")


def test_gitlab_dialect_policy_keeps_no_follow(monkeypatch):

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
        None, None, 307, "", {}, "https://gl.corp/api/v4/x") is None




def test_github_req_follows_307_and_records_rename_by_repo_id(echo_server):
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
    assert repo_rename.canonical_full_name("github", "Sinkear/FlowLoop") == "Sinkear/WorkLoop"
    assert repo_rename.full_name_for_id("github", "1445031888") == "Sinkear/WorkLoop"


def test_github_req_parses_new_name_from_location_directly(echo_server):
    from src.domains.mgmt.user import repo_manager

    base, _recorder = echo_server
    data, _headers = repo_manager._github_req_with_headers(
        "POST", f"{base}/repos/Sinkear/OldRepo/issues/2/comments",
        token="t0ken", body={"body": "x"})
    assert data["id"] == 2
    assert repo_rename.canonical_full_name("github", "Sinkear/OldRepo") == "Sinkear/NewRepo"


def test_github_req_no_location_gives_actionable_error(echo_server):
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




def test_repo_rename_cache_semantics():
    repo_rename.remember_rename("github", "1445031888", "Sinkear/FlowLoop", "Sinkear/WorkLoop")
    assert repo_rename.canonical_full_name("github", "sinkear/flowloop") == "Sinkear/WorkLoop"
    assert repo_rename.full_name_for_id("github", 1445031888) == "Sinkear/WorkLoop"
    assert repo_rename.canonical_repo_key("github:Sinkear/FlowLoop") == \
        "github:Sinkear/WorkLoop"
    assert repo_rename.canonical_full_name("github", "Sinkear/WorkLoop") == ""
    assert repo_rename.canonical_full_name("gitcode", "Sinkear/FlowLoop") == ""
    assert repo_rename.canonical_repo_key("chat:abc") == ""
    repo_rename.reset()
    assert repo_rename.canonical_full_name("github", "Sinkear/FlowLoop") == ""




def test_executor_injects_canonical_repo_identity():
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
    from src.domains.runtime.agents import executor

    env = {"REPO_FULL_NAME": "Sinkear/WorkLoop", "REPO_OWNER": "Sinkear",
           "REPO_NAME": "WorkLoop", "REPO_KEY": "github:Sinkear/WorkLoop"}
    executor._fill_repo_identity_env(env, repo_key="github:Sinkear/WorkLoop")
    assert env["REPO_NAME"] == "WorkLoop"




def test_git_credential_old_name_falls_back_to_canonical(monkeypatch):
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




def test_is_repo_rename_event_detection():
    from src.domains.runtime.routes import webhook as wh

    assert wh._is_repo_rename_event("repository", {"action": "renamed"})
    assert wh._is_repo_rename_event("repo.updated", {"action": "renamed"})
    assert not wh._is_repo_rename_event("repository", {"action": "deleted"})
    assert not wh._is_repo_rename_event("push", {"action": "renamed"})
    assert not wh._is_repo_rename_event("repository", {})


def test_handle_repo_renamed_refreshes_cache_and_managed_repo(monkeypatch):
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
