
import os

import sys

from unittest.mock import patch, MagicMock

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")

import asyncio

from fastapi import HTTPException

def _run(coro):
    import inspect
    if inspect.iscoroutine(coro):
        return asyncio.run(coro)
    return coro  

def test_add_collaborator_success():
    from src.domains.mgmt.user.repo_manager import add_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.return_value = {}
        ok = add_collaborator("tok", "owner", "repo", "hwc-dev-bot", "maintainer")
        assert ok[0] is True  
        url = mock_req.call_args[0][1]
        assert "/repos/owner/repo/collaborators/hwc-dev-bot" in url
        body = mock_req.call_args[0][3]
        assert body.get("permission") == "admin"  
        assert "permissions" not in body

def test_add_collaborator_developer_maps_push():
    from src.domains.mgmt.user.repo_manager import add_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.return_value = {}
        ok = add_collaborator("tok", "owner", "repo", "bot", "developer")
        assert ok[0] is True  
        assert mock_req.call_args[0][3].get("permission") == "push"

def test_add_collaborator_no_fallback():
    from src.domains.mgmt.user.repo_manager import add_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.side_effect = RuntimeError("fail")
        ok = add_collaborator("tok", "owner", "repo", "bot", "maintainer")
        assert mock_req.call_count == 1  
        assert ok[0] is False  

def test_add_collaborator_already_member():
    from src.domains.mgmt.user.repo_manager import add_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.side_effect = RuntimeError("用户已经是项目中的成员")
        ok = add_collaborator("tok", "owner", "repo", "bot", "maintainer")
        assert ok[0] is True  

def test_add_collaborator_already_invited():
    from src.domains.mgmt.user.repo_manager import add_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.side_effect = RuntimeError("用户已被邀请")
        ok = add_collaborator("tok", "owner", "repo", "bot", "maintainer")
        assert ok[0] is True  

def test_add_collaborator_no_username():
    from src.domains.mgmt.user.repo_manager import add_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        ok = add_collaborator("tok", "owner", "repo", "", "maintainer")
        assert ok[0] is False  
        mock_req.assert_not_called()

def test_remove_collaborator_success():
    from src.domains.mgmt.user.repo_manager import remove_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.return_value = {}
        ok = remove_collaborator("tok", "owner", "repo", "hwc-dev-bot")
        assert ok is True
        url = mock_req.call_args[0][1]
        assert "/repos/owner/repo/collaborators/hwc-dev-bot" in url
        assert mock_req.call_args[0][0] == "DELETE"

def test_remove_collaborator_404_ok():
    from src.domains.mgmt.user.repo_manager import remove_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.side_effect = RuntimeError("GitCode API DELETE failed (404): not found")
        ok = remove_collaborator("tok", "owner", "repo", "bot")
        assert ok is True

def test_remove_collaborator_error_false():
    from src.domains.mgmt.user.repo_manager import remove_collaborator
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.side_effect = RuntimeError("GitCode API DELETE failed (500): server error")
        ok = remove_collaborator("tok", "owner", "repo", "bot")
        assert ok is False

def test_list_user_invites():
    from src.domains.mgmt.user.repo_manager import list_user_invites, _req_query
    with patch("src.domains.mgmt.user.repo_manager._req_query") as mock_q:
        mock_q.return_value = {"content": [
            {"source_name": "owner/repo", "invitation_token": "tok1", "user_role": "开发者"}
        ]}
        invites = list_user_invites("bot_tok")
        assert len(invites) == 1
        assert invites[0]["invitation_token"] == "tok1"
        args = mock_q.call_args[0]
        assert args[0] == "GET"
        assert "/user/invite" in args[1]
        
        assert args[2] == "bot_tok"
        assert args[3] == {"page": 1, "per_page": 100}

def test_accept_invite_for_repo():
    from src.domains.mgmt.user.repo_manager import accept_invite_for_repo
    with patch("src.domains.mgmt.user.repo_manager.list_user_invites", return_value=[
        {"source_name": "other/repo", "invitation_token": "x"},
        {"source_name": "owner/repo", "invitation_token": "match_tok"},
    ]), patch("src.domains.mgmt.user.repo_manager.accept_project_invite", return_value=True) as mock_acc:
        ok = accept_invite_for_repo("bot_tok", "owner", "repo")
        assert ok is True
        mock_acc.assert_called_once_with("bot_tok", "match_tok")

def test_accept_invite_for_repo_no_match():
    from src.domains.mgmt.user.repo_manager import accept_invite_for_repo
    with patch("src.domains.mgmt.user.repo_manager.list_user_invites", return_value=[
        {"source_name": "other/repo", "invitation_token": "x"},
    ]), patch("src.domains.mgmt.user.repo_manager.accept_project_invite") as mock_acc:
        ok = accept_invite_for_repo("bot_tok", "owner", "repo")
        assert ok is False
        mock_acc.assert_not_called()

def test_get_member_permission():
    from src.domains.mgmt.user.repo_manager import get_member_permission
    with patch("src.domains.mgmt.user.repo_manager._req") as mock_req:
        mock_req.return_value = {"access_level": 40, "role_name": "Maintainer", "permission": "admin"}
        data = get_member_permission("tok", "owner", "repo", "grape_bot")
        assert data["access_level"] == 40
        url = mock_req.call_args[0][1]
        assert "/collaborators/grape_bot/permission" in url

def test_host_repo_global_bot_fail_rejects():
    import src.domains.mgmt.routes.repos as repos_mod
    from fastapi import HTTPException

    class FakeBody:
        full_name = "owner/repo"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}
    import contextlib
    with contextlib.ExitStack() as st:
        for m in _host_repo_mocks():
            st.enter_context(m)
        mock_add = st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.add_collaborator",
            return_value=(False, "邀请失败")))
        st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.get_member_permission",
            return_value={"access_level": 30, "role_name": "Developer"}))
        try:
            _run(repos_mod.host_repo(FakeBody(), fake_user, provider="gitcode"))
            assert False, "should have raised HTTPException"
        except HTTPException as e:
            assert e.status_code == 409
            assert e.detail.get("error_code") == "bot_permission_required"
        mock_add.assert_called_once()


def test_host_repo_global_bot_success():
    import src.domains.mgmt.routes.repos as repos_mod

    class FakeBody:
        full_name = "owner/repo"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}
    import contextlib
    with contextlib.ExitStack() as st:
        for m in _host_repo_mocks():
            st.enter_context(m)
        mock_add = st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.add_collaborator",
            return_value=(True, "")))
        mock_acc = st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.accept_invite_for_repo", return_value=True))
        _perm_calls = {"n": 0}
        def _perm(*_a, **_k):
            _perm_calls["n"] += 1
            return {"access_level": 30 if _perm_calls["n"] == 1 else 40,
                    "role_name": "Developer" if _perm_calls["n"] == 1 else "Maintainer"}
        mock_perm = st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.get_member_permission",
            side_effect=_perm))
        mock_udb = st.enter_context(patch.object(repos_mod, "user_db"))
        r = _run(repos_mod.host_repo(FakeBody(), fake_user, provider="gitcode"))
        assert "托管成功" in r["message"]
        mock_udb.add_managed_repo.assert_called_once()
        mock_add.assert_called_once()
        mock_acc.assert_called_once()
        assert mock_perm.called

def test_host_repo_global_bot_not_maintainer_rejects():
    import src.domains.mgmt.routes.repos as repos_mod
    from fastapi import HTTPException

    class FakeBody:
        full_name = "owner/repo"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}
    import contextlib
    with contextlib.ExitStack() as st:
        for m in _host_repo_mocks():
            st.enter_context(m)
        st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.add_collaborator",
            return_value=(True, "")))
        st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.accept_invite_for_repo",
            return_value=True))
        st.enter_context(patch(
            "src.domains.mgmt.user.repo_manager.get_member_permission",
            return_value={"access_level": 30, "role_name": "Developer"}))
        mock_udb = st.enter_context(patch.object(repos_mod, "user_db"))
        try:
            _run(repos_mod.host_repo(FakeBody(), fake_user, provider="gitcode"))
            assert False, "should have raised HTTPException"
        except HTTPException as e:
            assert e.status_code == 409
            assert e.detail.get("error_code") == "bot_permission_required"
        mock_udb.add_managed_repo.assert_not_called()


def test_set_repo_bot_token_updates_username():
    import src.domains.mgmt.routes.repos as repos_mod

    class FakeBody:
        full_name = "owner/repo"
        bot_token = "repo_bot_tok"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}

    
    _fake_cursor = MagicMock()
    _fake_cursor.fetchone.side_effect = [
        (1,),            
        (None,),         
    ]

    with patch.object(repos_mod, "_require_repo_bot_token_owner"), \
         patch.object(repos_mod, "update_managed_repo_bot_token", return_value={"ok": True, "warning": "", "related_repos": []}) as mock_upd, \
         patch.object(repos_mod, "update_managed_repo_bot_username") as mock_upd_username, \
         patch("src.kernel.session_manager.db") as mock_db, \
         patch("src.kernel.session_manager.db_lock"), \
         patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", return_value={"login": "repo-bot-login"}), \
         patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token_with_headers", return_value=({"login": "repo-bot-login"}, {})), \
         patch("src.domains.mgmt.vcs.GitCodeProvider.add_collaborator", return_value=True) as mock_add, \
         patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0), \
         patch.object(repos_mod, "get_user_token_for", return_value="owner_tok"), \
         patch("src.api.deps.check_repo_access"):
        mock_db.cursor.return_value = _fake_cursor
        _run(repos_mod.set_repo_bot_token(FakeBody(), fake_user))
        mock_upd.assert_called_once()
        mock_upd_username.assert_called_once()
        
        args = mock_add.call_args[0]
        
        assert args[0] == "owner_tok"  
        assert args[3] == "repo-bot-login"  

def test_set_repo_bot_token_invalid_token_returns_400():
    import src.domains.mgmt.routes.repos as repos_mod
    from fastapi import HTTPException

    class FakeBody:
        full_name = "owner/repo"
        bot_token = "invalid_tok"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}

    _fake_cursor = MagicMock()
    _fake_cursor.fetchone.return_value = (1,)  

    with patch.object(repos_mod, "_require_repo_bot_token_owner"), \
         patch("src.kernel.session_manager.db") as mock_db, \
         patch("src.kernel.session_manager.db_lock"), \
         patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token", side_effect=RuntimeError("401")), \
         patch("src.domains.mgmt.vcs.GitCodeProvider.verify_token_with_headers", side_effect=RuntimeError("401")), \
         patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0), \
         patch("src.api.deps.check_repo_access"), \
         patch.object(repos_mod, "update_managed_repo_bot_token") as mock_upd:
        mock_db.cursor.return_value = _fake_cursor
        try:
            _run(repos_mod.set_repo_bot_token(FakeBody(), fake_user))
            assert False, "Should raise HTTPException 400"
        except HTTPException as e:
            assert e.status_code == 400
            assert e.detail.get("error_code") == "TOKEN_INVALID"
        mock_upd.assert_not_called()  

def test_set_repo_bot_token_clear_empty():
    import src.domains.mgmt.routes.repos as repos_mod

    class FakeBody:
        full_name = "owner/repo"
        bot_token = ""

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}

    _fake_cursor = MagicMock()
    _fake_cursor.rowcount = 1  

    with patch.object(repos_mod, "_require_repo_bot_token_owner"), \
         patch("src.kernel.session_manager.db") as mock_db, \
         patch("src.kernel.session_manager.db_lock"), \
         patch("src.api.deps.check_repo_access"), \
         patch.object(repos_mod, "_remove_old_bot_collaborator"):
        mock_db.cursor.return_value = _fake_cursor
        result = _run(repos_mod.set_repo_bot_token(FakeBody(), fake_user))
        assert result["message"] == "Bot Token 已清除"
        assert result["bot_username"] == ""
        
        _sqls = [c.args[0] for c in _fake_cursor.execute.call_args_list]
        assert any("bot_token_status=''" in _sql for _sql in _sqls)

def test_remove_managed_repo_removes_collaborators():
    import src.domains.mgmt.routes.repos as repos_mod
    from src.kernel.session_manager import db as _sdb, db_lock as _sdl

    class FakeBody:
        full_name = "owner/repo"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}

    
    with _sdl:
        _sdb.cursor().execute("DELETE FROM managed_repos WHERE repo_key='gitcode:owner/repo'")
        _sdb.cursor().execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, bot_gitcode_token, bot_username) "
            "VALUES ('gitcode:owner/repo', 'owner', 'repo', 'owner/repo', 'repo_tok', 'repo-bot-login')")
        _sdb.commit()
    try:
        def fake_managed(user_id):
            return [{"repo_key": "gitcode:owner/repo", "full_name": "owner/repo",
                     "bot_gitcode_token": "repo_tok", "bot_username": "repo-bot-login"}]

        from src.domains.mgmt.vcs import GitCodeProvider
        with patch.object(repos_mod, "_check_unmanage_vcs_permission"), \
                patch.object(GitCodeProvider, "get_user_login", return_value="owner"), \
                patch.object(repos_mod, "get_user_token_for", return_value="user_tok"), \
                patch.object(repos_mod, "get_bot_token", return_value="bot_tok"), \
                patch.object(repos_mod, "with_oauth_token",
                             side_effect=lambda u, p, fn, *a, **k: fn("user_tok")), \
                patch("src.domains.mgmt.user.repo_manager._get_managed_webhook", return_value=None), \
                patch("src.domains.mgmt.user.repo_manager.resolve_bot_username", return_value="hwc-dev-bot"), \
                patch("src.domains.mgmt.user.repo_manager.remove_collaborator") as mock_rm, \
                patch("src.domains.mgmt.user.db.get_host_user_id", return_value=0), \
                patch.object(repos_mod, "user_db") as mock_udb, \
                patch("src.kernel.repo_cleanup.cascade_cleanup_repo_data", return_value={}), \
                patch("src.api.session_store.remove_agent_sessions"):
            mock_udb.get_managed_repos.side_effect = fake_managed
            mock_udb.remove_managed_repo.return_value = {"full_name": "owner/repo", "webhook_id": None}
            _run(repos_mod.remove_managed_repo(FakeBody(), fake_user))
            assert mock_rm.call_count == 2
            usernames = [c.args[3] for c in mock_rm.call_args_list]
            assert "hwc-dev-bot" in usernames
    finally:
        with _sdl:
            _sdb.cursor().execute("DELETE FROM managed_repos WHERE repo_key='gitcode:owner/repo'")
            _sdb.commit()


def test_fetch_repos_uses_permission_field_no_nplus1():
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    repos_payload = [
        {"full_name": "me/own-repo", "name": "own-repo",
         "owner": {"login": "me"}, "permission": {"pull": True, "push": True, "admin": True}},
        {"full_name": "org/repo-admin", "name": "repo-admin",
         "owner": {"login": "org"}, "permission": {"pull": True, "push": True, "admin": True}},
        {"full_name": "org/repo-member", "name": "repo-member",
         "owner": {"login": "org"}, "permission": {"pull": True, "push": False, "admin": False}},
    ]

    calls = []
    def fake_req(method, url, token="", body=None, with_headers=False):
        calls.append(url)
        payload = {"login": "me"} if url.endswith("/user") else (
            repos_payload if "/user/repos" in url else {})
        return (payload, {"total_count": str(len(repos_payload))}) if with_headers else payload

    with patch("src.domains.mgmt.user.repo_manager._req", side_effect=fake_req) as mock_req:
        result = fetch_repos_with_role("tok")

    assert len([u for u in calls if "/user/repos" in u]) == 1
    assert any(u.endswith("/user") for u in calls)
    assert any("/users/me/orgs" in u for u in calls)
    assert not any("collaborators" in u for u in calls), "不应调用 collaborator API"

    by_name = {r["full_name"]: r["is_admin"] for r in result}
    assert by_name["me/own-repo"] is True        
    assert by_name["org/repo-admin"] is True     
    assert by_name["org/repo-member"] is False   


def test_fetch_repos_survives_same_name_group_across_page_boundary():
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    page1 = [{"full_name": f"owner{i}/repo{i}", "name": f"repo{i}",
              "owner": {"login": f"owner{i}"}, "permission": {}} for i in range(99)]
    page1.append({"full_name": "a/grape", "name": "grape",
                  "owner": {"login": "a"}, "permission": {}})
    page2 = [{"full_name": "a/grape", "name": "grape", "owner": {"login": "a"},
              "permission": {}},
             {"full_name": "grape-dev/grape", "name": "grape",
              "owner": {"login": "grape-dev"}, "permission": {}},
             {"full_name": "z/last", "name": "last", "owner": {"login": "z"},
              "permission": {}}]
    pages = {1: page1, 2: page2}
    urls = []

    def fake_req(method, url, token="", body=None, with_headers=False):
        urls.append(url)
        if url.endswith("/user"):
            payload = {"login": "probe-login"}
        elif "per_page=100" in url:
            payload = pages.get(_page_no(url), [])
        else:
            payload = []
        return (payload, {"total_count": "102"}) if with_headers else payload

    def _page_no(url):
        import urllib.parse
        return int(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["page"][0])

    with patch("src.domains.mgmt.user.repo_manager._req", side_effect=fake_req):
        result = fetch_repos_with_role("tok")

    names = [r["full_name"] for r in result]
    assert "grape-dev/grape" in names, "同组跨页被漏掉的仓必须拿回来"
    assert len(names) == len(set(names)) == 102, f"应去重且全量 102 条，实际 {len(names)}"
    assert not any("sort=" in u for u in urls), "请求不能带 sort（上游同名组跨页会丢条）"

def test_fetch_repos_tops_up_when_page_fetch_falls_short():
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    full = [{"full_name": f"owner{i}/repo{i}", "name": f"repo{i}",
             "owner": {"login": f"owner{i}"}, "permission": {}} for i in range(100)]
    full += [{"full_name": "x/missing-a", "name": "missing-a", "owner": {"login": "x"},
              "permission": {}},
             {"full_name": "x/missing-b", "name": "missing-b", "owner": {"login": "x"},
              "permission": {}}]
    urls = []

    def fake_req(method, url, token="", body=None, with_headers=False):
        urls.append(url)
        if url.endswith("/user"):
            payload = {"login": "probe-login"}
        else:
            import urllib.parse
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            page, per = int(q["page"][0]), int(q["per_page"][0])
            if per == 100:
                
                payload = full[:100] if page == 1 else []
            else:
                payload = full[(page - 1) * per: page * per]
        return (payload, {"total_count": "102"}) if with_headers else payload

    with patch("src.domains.mgmt.user.repo_manager._req", side_effect=fake_req):
        result = fetch_repos_with_role("tok")

    names = [r["full_name"] for r in result]
    assert len(names) == 102, f"复核应补齐到 102 条，实际 {len(names)}"
    assert "x/missing-a" in names and "x/missing-b" in names, "缺的仓必须通过 per_page=50 补回"
    assert any("per_page=50" in u for u in urls), "只有真发过复核请求才算补齐"


def test_req_with_headers_keeps_headers_after_pat_scope_fallback():
    from src.domains.mgmt.user import repo_manager as rm

    class _Resp:
        def __init__(self, code, text, payload):
            self.status_code = code
            self.text = text
            self.headers = {"total_count": "7"} if code == 200 else {}
            self._payload = payload

        def json(self):
            return self._payload

    first = _Resp(403, "forbidden", None)
    second = _Resp(200, '[{"full_name": "a/b"}]', [{"full_name": "a/b"}])

    def fake_retry(method, url, token, resp, send):
        return send("alt-token")

    with patch.object(rm._requests, "get", side_effect=[first, second]), \
            patch.object(rm, "retry_pat_scope_403", side_effect=fake_retry):
        data, headers = rm._req("GET", "https://gitcode.com/api/v5/user/repos",
                                token="pat", with_headers=True)

    assert data == [{"full_name": "a/b"}]
    assert headers == {"total_count": "7"}, f"回落丢了响应头：{headers!r}"


def _fake_global_cred():
    from src.domains.mgmt.auth.credential_resolver import CredentialResolution
    return CredentialResolution(ok=True, token="gbt", source="global",
                                login="hwc-dev-bot", level="global_bot",
                                agent_identity="bot")


def _host_repo_mocks():
    from src.domains.mgmt.vcs import GitCodeProvider
    return [
        patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
              return_value=_fake_global_cred()),
        patch("src.domains.mgmt.user.repo_manager._req",
              side_effect=lambda method, url, token="", body=None, **kw: (
                  {"login": "tester"} if str(url).endswith("/user")
                  else ([] if "/hooks" in str(url) and method == "GET"
                        else ({"id": 1} if "/hooks" in str(url)
                              else {"access_level": 40, "role_name": "Maintainer"})))),
        patch.object(repos_mod_import(), "get_user_token_for", return_value="user_tok"),
        patch.object(repos_mod_import(), "with_oauth_token",
                     side_effect=lambda u, p, fn, *a, **k: fn("user_tok")),
        patch.object(GitCodeProvider, "get_user_login", return_value="owner"),
        patch("src.domains.mgmt.user.db.get_webhook_url", return_value="http://wh/webhook/gitcode"),
        patch("src.domains.mgmt.user.db.get_global_bot_token_for", return_value="gbt"),
        patch("src.domains.mgmt.user.repo_manager.resolve_bot_username", return_value="hwc-dev-bot"),
        patch("src.domains.mgmt.user.repo_manager.find_existing_webhook", return_value=None),
        patch.object(repos_mod_import(), "find_existing_webhook", return_value=None),
        patch("src.domains.mgmt.user.db.set_host_status"),
        patch("src.api.session_store.ensure_default_agent_sessions"),
        patch("src.domains.runtime.onboarding.cleanup_stale_repo_data"),
    ]

def repos_mod_import():
    import src.domains.mgmt.routes.repos as _rm
    return _rm

def test_host_repo_global_bot_not_maintainer_falls_back_path_b():
    import src.domains.mgmt.routes.repos as repos_mod
    from fastapi import HTTPException

    class FakeBody:
        full_name = "owner/repo"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}
    import contextlib
    with contextlib.ExitStack() as st:
        for m in _host_repo_mocks():
            st.enter_context(m)
        st.enter_context(patch("src.domains.mgmt.user.repo_manager.add_collaborator", return_value=(False, "无权限")))
        st.enter_context(patch("src.domains.mgmt.user.repo_manager.get_member_permission",
                               return_value={"access_level": 30, "role_name": "Developer"}))
        st.enter_context(patch.object(repos_mod, "user_db"))
        try:
            _run(repos_mod.host_repo(FakeBody(), fake_user, provider="gitcode"))
            assert False, "global bot 已配置且无维护者权限时应拒绝托管"
        except HTTPException as e:
            assert e.status_code == 409
            assert e.detail.get("error_code") == "bot_permission_required"

def test_host_repo_global_bot_fail_falls_back_path_b():
    import src.domains.mgmt.routes.repos as repos_mod
    from fastapi import HTTPException

    class FakeBody:
        full_name = "owner/repo"

    fake_user = {"id": 1, "username": "tester", "auth_type": "session_token"}
    import contextlib
    with contextlib.ExitStack() as st:
        for m in _host_repo_mocks():
            st.enter_context(m)
        st.enter_context(patch("src.domains.mgmt.user.repo_manager.add_collaborator",
                               return_value=(False, "邀请失败")))
        st.enter_context(patch("src.domains.mgmt.user.repo_manager.get_member_permission",
                               side_effect=RuntimeError("perm check failed")))
        st.enter_context(patch.object(repos_mod, "user_db"))
        try:
            _run(repos_mod.host_repo(FakeBody(), fake_user, provider="gitcode"))
            assert False, "全局 bot 邀请失败时应拒绝托管"
        except HTTPException as e:
            assert e.status_code == 409
            assert e.detail.get("error_code") == "bot_permission_required"
