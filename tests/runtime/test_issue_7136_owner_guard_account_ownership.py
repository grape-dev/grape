"""Issue #7136：owner 守卫按账号归属判定 bot（同名属主回归）。

回归场景（生产实测）：平台 bot 的用户名在保存 bot token 时由 `/user` 的 login 派生，
所以「登记 bot 名 == bot 凭据 login」恒真。据此判 bot 等于「owner 名 == 平台 bot 账号名
就拒绝」——个人 PAT 被配成平台 bot token 时，被拦的正是仓库属主本人。

覆盖：
- 同名属主（登记名 == bot 凭据 login，且仓库确实在该账号名下）放行；
- 真 bot（owner 段就是 bot 账号，且该账号名下没有这个仓）仍 400，文案给出可执行写法；
- 同名但账号 id 不同 → 放行；账号事实不可得 → fail-open 并留 log.debug；
- `gitcode:<owner>` 与裸 owner 同判据、同 ident/repo_key；
- owner 账号事实解析：仓库元数据可读 / 干净 404 回落账号接口 / 上游异常不可判定；
- 缓存键含 owner+repo 维度；owner 未命中登记名时不探测上游。
"""
import os
import sys

SRC = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, SRC)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC, "data", "test_sessions.db"))

from src.kernel import repo_key as rk  # noqa: E402

OWNER = "and-zj2"
ACCOUNT_ID = "686f9c9f63185a7efec212fc"
BOT_RECORD = {"username": OWNER, "id": ACCOUNT_ID, "type": "", "verified": True,
              "id_source": "credential"}


class TestOwnerGuardAccountOwnership:
    def test_same_name_owner_owning_the_repo_passes(self):
        # 生产回归点：该账号名下确有此仓 → 放行（不再因同名/同账号被判 bot）。
        assert rk.validate_owner_repo(OWNER, "hello-blog80", [BOT_RECORD],
                                      owner_id=ACCOUNT_ID, owner_owns_repo=True) == ""

    def test_same_name_owner_without_repo_under_it_is_rejected(self):
        assert (rk.validate_owner_repo(OWNER, "hello-blog80", [BOT_RECORD],
                                       owner_id=ACCOUNT_ID, owner_owns_repo=False)
                == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT)

    def test_different_account_id_passes(self):
        assert rk.validate_owner_repo(OWNER, "hello-blog80", [BOT_RECORD],
                                      owner_id="42", owner_owns_repo=False) == ""

    def test_platform_reported_user_type_still_rejected(self):
        # 生产形态：`/user` 对 bot 凭据账号上报 type=user（`type` 只取平台值，不再合成
        # bot）。归属证据齐全（同 id + 该账号名下无此仓）时 type 不得成为放行口。
        for _type in ("user", "User", "human", "normal"):
            rec = dict(BOT_RECORD, type=_type)
            assert (rk.validate_owner_repo(OWNER, "hello-blog80", [rec],
                                           owner_id=ACCOUNT_ID, owner_owns_repo=False)
                    == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT), _type

    def test_missing_account_facts_fail_open(self):
        # 账号事实不可得：不得回落到名字等值拦截。
        assert rk.validate_owner_repo(OWNER, "hello-blog80", [BOT_RECORD],
                                      owner_id="", owner_owns_repo=None) == ""
        assert rk.validate_owner_repo(OWNER, "hello-blog80",
                                      [{"username": OWNER, "id": "", "type": ""}],
                                      owner_id=ACCOUNT_ID, owner_owns_repo=False) == ""

    def test_account_fact_unavailable_is_not_a_rejection(self):
        # 仓库归属不可判定（上游异常）→ 放行，避免把 5xx/鉴权失败渲染成「owner 是 bot」。
        assert rk.validate_owner_repo(OWNER, "hello-blog80", [BOT_RECORD],
                                      owner_id=ACCOUNT_ID, owner_owns_repo=None) == ""

    def test_provider_prefix_shares_the_same_verdict(self):
        for owns in (True, False):
            bare = rk.validate_owner_repo(OWNER, "hello-blog80", [BOT_RECORD],
                                          owner_id=ACCOUNT_ID, owner_owns_repo=owns)
            prefixed = rk.validate_owner_repo(f"gitcode:{OWNER}", "hello-blog80",
                                              [BOT_RECORD], owner_id=ACCOUNT_ID,
                                              owner_owns_repo=owns)
            assert bare == prefixed, (owns, bare, prefixed)


class TestOwnerFactResolution:
    """`resolve_owner_account`：仓库元数据 → 账号接口回落 → 不可判定。"""

    @staticmethod
    def _resolve(provider="gitcode", owner=OWNER, repo="hello-blog80",
                 info=None, user=None, token="TOK", raise_on=()):
        from unittest.mock import MagicMock, patch

        class _Client:
            def __init__(self, *a, **kw):
                pass

            def get_repo_info(self, timeout=None):
                if "repo_info" in raise_on:
                    raise RuntimeError("network down")
                return info

            def get_user(self, username, timeout=None):
                if "user" in raise_on:
                    raise RuntimeError("network down")
                return user

        from src.domains.mgmt.vcs import owner_identity as oi

        with patch("src.domains.runtime.public.VcsApiClient", _Client), \
             patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value=token), \
             patch.object(oi, "log", MagicMock()) as fake_log:
            return oi.resolve_owner_account(provider, owner, repo), fake_log

    def test_repo_metadata_proves_ownership(self):
        fact, _log = self._resolve(info={"id": 1, "owner": {"login": OWNER,
                                                           "id": ACCOUNT_ID,
                                                           "type": "User"}})
        assert fact["owns_repo"] is True
        assert fact["id"] == ACCOUNT_ID and fact["source"] == "repo_metadata"

    def test_gitlab_namespace_is_used_for_the_owner_fact(self):
        fact, _log = self._resolve(info={"id": 1, "namespace": {"id": 77, "kind": "group"}})
        assert fact["owns_repo"] is True and fact["id"] == "77"

    def test_gitlab_group_prefers_namespace_over_the_creator(self):
        # GitLab 组项目同时带 owner（创建者个人）与 namespace（组）：归属取 namespace。
        fact, _log = self._resolve(provider="gitlab", info={
            "id": 1,
            "owner": {"id": 123, "type": "User"},
            "namespace": {"id": 77, "kind": "group"},
        })
        assert fact["id"] == "77", fact

    def test_non_gitlab_platforms_keep_the_owner_key(self):
        fact, _log = self._resolve(provider="gitcode", info={
            "id": 1,
            "owner": {"id": 123, "type": "User"},
            "namespace": {"id": 77, "kind": "group"},
        })
        assert fact["id"] == "123", fact

    def test_clean_404_falls_back_to_the_account_endpoint(self):
        fact, _log = self._resolve(
            info={"error": "HTTP 404", "status_code": 404},
            user={"id": ACCOUNT_ID, "login": OWNER, "type": "User"})
        assert fact["owns_repo"] is False
        assert fact["id"] == ACCOUNT_ID and fact["source"] == "user_endpoint"

    def test_gitlab_bot_flag_maps_to_bot_type(self):
        fact, _log = self._resolve(
            info={"error": "HTTP 404", "status_code": 404},
            user={"id": 9, "username": OWNER, "bot": True})
        assert fact["owns_repo"] is False and fact["type"] == "bot"

    def test_upstream_failure_is_undecidable(self):
        fact, log = self._resolve(info={"error": "HTTP 500", "status_code": 500})
        assert fact is None and log.debug.called
        fact, log = self._resolve(raise_on=("repo_info",))
        assert fact is None and log.debug.called

    def test_no_bot_token_is_undecidable(self):
        fact, log = self._resolve(token="")
        assert fact is None
        _msg = " ".join(str(a) for a in log.debug.call_args_list[0][0])
        assert OWNER in _msg and "hello-blog80" in _msg

    def test_account_endpoint_failure_keeps_ownership_fact_without_id(self):
        fact, log = self._resolve(info={"error": "HTTP 404", "status_code": 404},
                                  raise_on=("user",))
        assert fact["owns_repo"] is False and fact["id"] == ""
        assert log.debug.called


class TestOwnerGuardInTheRequestPath:
    """`_repo_token` 真实链路（只桩端口）：登记名/凭据 login/owner 账号事实。"""

    @staticmethod
    def _token_result(owner, owner_fact, repo="hello-blog80", credential_login=OWNER,
                      credential_type=None):
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        class _Prov:
            def verify_token(self, token):
                info = {"login": credential_login, "id": ACCOUNT_ID}
                if credential_type is not None:
                    info["type"] = credential_type
                return info

        g._bot_names_cache.update({"ts": 0.0, "provider": "", "names": []})
        g._bot_identity_cache.clear()
        with patch("src.domains.mgmt.public.get_global_bot_usernames_for",
                   return_value=[OWNER]), \
             patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value="SECRET-TOKEN-VALUE"), \
             patch("src.domains.mgmt.vcs.factory.create_provider",
                   return_value=_Prov()), \
             patch("src.domains.mgmt.public.get_owner_account_identity",
                   return_value=owner_fact):
            try:
                g._repo_token(owner, repo, {"auth_type": "api_key"}, "gitcode")
                return None
            except HTTPException as e:
                return e

    def test_reported_regression_passes_validation(self):
        # #7136 生产场景：登记名 == bot 凭据 login == 属主名；仓库确在该账号名下。
        e = self._token_result(OWNER, {"id": ACCOUNT_ID, "owns_repo": True})
        assert e is not None and e.status_code == 424, "越过 400 后应停在 424 凭据层"

    def test_same_name_other_account_passes_validation(self):
        e = self._token_result(OWNER, {"id": "42", "owns_repo": False})
        assert e is not None and e.status_code == 424

    def test_real_bot_rejected_with_actionable_detail(self):
        e = self._token_result(OWNER, {"id": ACCOUNT_ID, "owns_repo": False})
        assert e is not None and e.status_code == 400
        _detail = e.detail
        assert _detail["error_code"] == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT
        assert _detail["provider"] == "gitcode"
        # 可执行写法：合规 owner 形态 + bot 账号配置入口。
        assert "gitcode:" in _detail["action"]
        assert "/api/admin/repo-platforms/gitcode/bot" in _detail["action"]
        assert _detail["hint"]

    def test_unavailable_owner_fact_fails_open(self):
        e = self._token_result(OWNER, None)
        assert e is not None and e.status_code == 424, "不可判定时应放行"

    def test_real_bot_reporting_user_type_is_rejected_400(self):
        # QA 复现路径：生产解析器把 `/user` 的 type=User 原样写进登记记录，
        # 归属证据齐全时 `_repo_token` 必须仍停在 400（不得落到 424）。
        e = self._token_result(OWNER, {"id": ACCOUNT_ID, "owns_repo": False},
                               credential_type="User")
        assert e is not None and e.status_code == 400
        _detail = e.detail
        assert isinstance(_detail, dict)
        assert _detail.get("error_code") == rk.REPO_IDENTITY_ERR_OWNER_IS_BOT

    def test_prefix_form_shares_ident_and_repo_key(self):
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        def _capture(owner):
            seen = {}

            def _breaker(ident):
                seen["ident"] = ident
                return False

            def _scope(user, target):
                seen["rk"] = target
                raise HTTPException(status_code=403, detail={"code": 403, "message": "stop"})

            g._bot_names_cache.update({"ts": 0.0, "provider": "", "names": []})
            g._bot_identity_cache.clear()
            with patch("src.domains.mgmt.public.get_global_bot_usernames_for",
                       return_value=[OWNER]), \
                 patch("src.domains.mgmt.public.get_owner_account_identity",
                       return_value={"id": ACCOUNT_ID, "owns_repo": True}), \
                 patch.object(g, "_repo_404_breaker_open", side_effect=_breaker), \
                 patch.object(g, "check_session_repo_scope", side_effect=_scope):
                try:
                    g._repo_token(owner, "hello-blog80",
                                  {"auth_type": "session_token"}, "gitcode")
                except HTTPException:
                    pass
            return seen

        bare = _capture(OWNER)
        prefixed = _capture(f"gitcode:{OWNER}")
        assert bare["ident"] == prefixed["ident"] == f"gitcode:{OWNER}/hello-blog80"
        assert bare["rk"] == prefixed["rk"] == f"gitcode:{OWNER}/hello-blog80"

    def test_non_matching_owner_does_not_probe_the_owner_account(self):
        # 桩打在探测函数本体上：owner_account_fact 对门面异常是 fail-open（except Exception），
        # 用门面侧 side_effect 断言会永真；这里改为对调用计数断言，真探测即失败。
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        g._bot_names_cache.update({"ts": __import__("time").monotonic(),
                                   "provider": "gitcode", "names": [OWNER]})
        g._bot_identity_cache.clear()
        with patch.object(g, "_probe_owner_account") as probe:
            try:
                g._repo_token("someone-else", "hello-blog80", {"auth_type": "api_key"},
                              "gitcode")
            except HTTPException:
                pass
        probe.assert_not_called()

    def test_gitlab_subgroup_owner_passes_the_structure_precheck(self):
        # 结构前置校验必须带 provider：GitLab 多级 namespace 的 owner 段本身含 '/'，
        # 漏传 provider 会按 gitcode 口径前置 400，把存量子组仓库直接判成畸形身份。
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g
        from src.kernel import repo_key as _rk

        g._bot_names_cache.update({"ts": __import__("time").monotonic(),
                                   "provider": "gitlab", "names": []})
        g._bot_identity_cache.clear()
        with patch.object(_rk, "_namespace_provider", return_value=True), \
                patch.object(g, "_probe_owner_account", return_value={"id": "42",
                                                                     "owns_repo": True}):
            try:
                g._repo_token("grp/sub", "proj", {"auth_type": "api_key"}, "gitlab")
            except HTTPException as e:
                assert not (e.status_code == 400
                            and e.detail.get("error_code") == "INVALID_REPO_FULL_NAME"), e.detail

    def test_malformed_repo_is_rejected_before_any_owner_probe(self):
        # Issue #7136 复审：结构校验（#4087）必须先于归属探测，畸形段不得带 bot 凭据打上游。
        import pytest
        from unittest.mock import patch
        from fastapi import HTTPException
        from src.api import git_repo_api as g

        g._bot_names_cache.update({"ts": __import__("time").monotonic(),
                                   "provider": "gitcode", "names": [OWNER]})
        g._bot_identity_cache.clear()
        with patch.object(g, "_probe_owner_account") as probe:
            with pytest.raises(HTTPException) as ei:
                g._repo_token(OWNER, "../evil", {"auth_type": "api_key"}, "gitcode")
        assert ei.value.status_code == 400
        assert ei.value.detail["error_code"] == "INVALID_REPO_FULL_NAME"
        probe.assert_not_called()


class TestOwnerFactCache:
    def test_cache_key_carries_the_owner_and_repo_dimension(self):
        from unittest.mock import patch
        from src.api import git_repo_api as g

        g._bot_identity_cache.clear()
        calls = []

        def _probe(provider, owner, repo):
            calls.append((provider, owner, repo))
            return {"id": ACCOUNT_ID, "owns_repo": repo == "hello-blog80"}

        with patch.object(g, "_probe_owner_account", side_effect=_probe):
            a = g._owner_account_fact("gitcode", OWNER, "hello-blog80")
            b = g._owner_account_fact("gitcode", "and-zj2", "other-repo")
            c = g._owner_account_fact("gitcode", OWNER, "hello-blog80")
        assert a["owns_repo"] is True and b["owns_repo"] is False
        assert c == a, "同 (provider, owner, repo) 命中缓存"
        assert len(calls) == 2, "不同仓库必须各探一次（归属是仓库维度的事实）"
        g._bot_identity_cache.clear()

    def test_unprovable_facts_use_a_short_ttl(self):
        # 不可判定与「该账号名下无此仓」都能被一次上游抖动翻转，缓存必须短于正证据。
        import time
        from unittest.mock import patch
        from src.api import git_repo_api as g

        key = ("owner_fact", "gitcode", OWNER, "hello-blog80")
        for fact in (None, {"id": ACCOUNT_ID, "owns_repo": False}):
            g._bot_identity_cache.clear()
            with patch.object(g, "_probe_owner_account", return_value=fact):
                now = time.monotonic()
                g._owner_account_fact("gitcode", OWNER, "hello-blog80")
            _ttl = g._bot_identity_cache[key][1] - now
            # 允许调用本身的耗时（now 取自调用前）。
            assert 0 < _ttl <= g._OWNER_FACT_NEGATIVE_TTL_S + 1.0, (fact, _ttl)
        g._bot_identity_cache.clear()
        with patch.object(g, "_probe_owner_account",
                          return_value={"id": ACCOUNT_ID, "owns_repo": True}):
            now = time.monotonic()
            g._owner_account_fact("gitcode", OWNER, "hello-blog80")
        assert g._bot_identity_cache[key][1] - now > g._OWNER_FACT_NEGATIVE_TTL_S
        g._bot_identity_cache.clear()


class TestBotIdentityIsNotSynthesisedFromTheName:
    def test_matching_registration_keeps_the_platform_type(self):
        from unittest.mock import patch
        from src.domains.mgmt import public as p

        class _Prov:
            def verify_token(self, token):
                return {"login": OWNER, "id": ACCOUNT_ID}

        with patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value="tok"), \
             patch("src.domains.mgmt.vcs.factory.create_provider",
                   return_value=_Prov()):
            rec = p.get_global_bot_account_identity("gitcode", OWNER)
        # 平台没报类型 → type 为空（旧实现此处合成 "bot" 并 verified=True）。
        assert rec["id"] == ACCOUNT_ID and rec["id_source"] == "credential"
        assert rec["type"] == "", "不得由名字等值合成 bot 类型"

    def test_reported_bot_type_is_passed_through(self):
        from unittest.mock import patch
        from src.domains.mgmt import public as p

        class _Prov:
            def verify_token(self, token):
                return {"login": OWNER, "id": ACCOUNT_ID, "type": "Bot"}

        with patch("src.domains.mgmt.user.db.get_global_bot_token_for",
                   return_value="tok"), \
             patch("src.domains.mgmt.vcs.factory.create_provider",
                   return_value=_Prov()):
            rec = p.get_global_bot_account_identity("gitcode", OWNER)
        assert rec["type"] == "bot"