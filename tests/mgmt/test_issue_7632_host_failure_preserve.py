"""Issue #7632：托管失败不得清零 webhook 凭据与场景/bot 标识，失败后必须与上游对账。

锁定五条口径（对应审查清单 I1–I6）：

1. 失败保留：``add_managed_repo`` 的 ``None`` 保留哨兵覆盖 **webhook_id /
   dev_scene / bot_username** 三列（UPDATE 保留存量、INSERT 落默认空值）；
   显式 ``0`` / ``""`` 仍是清零语义。
2. 失败兜底注册：托管/修复失败分支不得改写既有凭据（用哨兵传参）。
3. 归属回收保留：``clear_managed_repo_org_binding`` 不清 webhook_id，落
   ``webhook_pending`` 待与上游核对；绑定投影带 host_status，pending 行必须走
   重托管对账。
4. 失败对账：``reconcile_after_host_failure`` 命中上游 hook → 复用写回；上游确认
   无 hook → 只清 webhook_id、保留 secret；查不到结论 → 不动凭据；带冷却。
5. 组织管理员放行：同组织 owner/admin 可重新托管他人托管的组织仓；普通成员与
   跨组织仍被守卫拦截。
"""
from __future__ import annotations

import uuid

import pytest

from src.kernel.session_manager import db, db_lock


def _new_repo():
    suffix = uuid.uuid4().hex[:8]
    owner = f"i7632host{suffix}"
    return owner, f"gitcode:{owner}/{suffix}"


def _cleanup(repo_key: str):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (repo_key,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (repo_key,))
        db.commit()


def _seed_row(repo_key: str, *, webhook_id: int = 0, secret: str = "",
              org_id: str = "", host_user_id: str = "", host_status: str = "",
              dev_scene: str = "", bot_username: str = ""):
    from src.domains.mgmt.user.db import add_managed_repo, set_host_status
    owner, repo = repo_key.split(":", 1)[1].split("/", 1)
    add_managed_repo(repo_key, owner, repo, webhook_id=webhook_id,
                     webhook_secret=secret, org_id=org_id,
                     host_user_id=host_user_id, dev_scene=dev_scene,
                     bot_username=bot_username)
    if host_status:
        set_host_status(repo_key, host_status)


def _row(repo_key: str):
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT webhook_id, COALESCE(webhook_secret,''), COALESCE(org_id,''), "
            "COALESCE(host_status,''), COALESCE(host_step,''), COALESCE(host_error,''), "
            "COALESCE(dev_scene,''), COALESCE(bot_username,'') "
            "FROM managed_repos WHERE repo_key=?", (repo_key,))
        return c.fetchone()


def _secret(repo_key: str) -> str:
    from src.domains.mgmt.user.db import get_webhook_secret
    return get_webhook_secret(repo_key) or ""


class TestAddManagedRepoPreserveSentinel:
    """三列 None 哨兵：失败兜底注册不得清零既有值。"""

    def test_none_sentinel_keeps_all_three_columns(self):
        from src.domains.mgmt.user.db import add_managed_repo
        owner, repo_key = _new_repo()
        try:
            add_managed_repo(repo_key, owner, "repo", webhook_id=321,
                             webhook_secret="s3cret",
                             dev_scene="scene-a", bot_username="grape_bot")
            add_managed_repo(repo_key, owner, "repo", webhook_id=None,
                             dev_scene=None, bot_username=None)
            row = _row(repo_key)
            assert row[0] == 321
            assert _secret(repo_key) == "s3cret"
            assert row[6] == "scene-a"
            assert row[7] == "grape_bot"
        finally:
            _cleanup(repo_key)

    def test_explicit_zero_and_empty_still_clear(self):
        from src.domains.mgmt.user.db import add_managed_repo
        owner, repo_key = _new_repo()
        try:
            add_managed_repo(repo_key, owner, "repo", webhook_id=321,
                             dev_scene="scene-a", bot_username="grape_bot")
            add_managed_repo(repo_key, owner, "repo", webhook_id=0,
                             dev_scene="", bot_username="")
            row = _row(repo_key)
            assert row[0] == 0
            assert row[6] == ""
            assert row[7] == ""
        finally:
            _cleanup(repo_key)

    def test_omitted_identity_fields_keep_existing(self):
        from src.domains.mgmt.user.db import add_managed_repo
        owner, repo_key = _new_repo()
        try:
            add_managed_repo(repo_key, owner, "repo", webhook_id=321,
                             dev_scene="scene-a", bot_username="grape_bot")
            add_managed_repo(repo_key, owner, "repo", webhook_id=322)
            row = _row(repo_key)
            assert row[0] == 322
            assert row[6] == "scene-a"
            assert row[7] == "grape_bot"
        finally:
            _cleanup(repo_key)

    def test_insert_with_none_falls_back_to_defaults(self):
        from src.domains.mgmt.user.db import add_managed_repo
        owner, repo_key = _new_repo()
        try:
            add_managed_repo(repo_key, owner, "repo", webhook_id=None,
                             dev_scene=None, bot_username=None)
            row = _row(repo_key)
            assert row[0] == 0
            assert row[6] == ""
            assert row[7] == ""
        finally:
            _cleanup(repo_key)


class TestOrgBindingReclaimKeepsHook:
    def test_reclaim_keeps_hook_and_secret_marks_pending(self):
        from src.domains.mgmt.user.org_db import (
            clear_managed_repo_org_binding, create_org,
        )
        owner, repo_key = _new_repo()
        org = create_org(name="i7632", slug=f"i7632-{uuid.uuid4().hex[:8]}",
                         owner_id="i7632-owner-uid")
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret", org_id=org["id"])
            changed = clear_managed_repo_org_binding(repo_key, org["id"])
            assert changed == 1
            row = _row(repo_key)
            assert row[0] == 321                       # hook id 保留
            assert _secret(repo_key) == "s3cret"       # 密钥保留
            assert row[2] == ""                        # 归属退回未归属
            assert row[3] == "webhook_pending"         # 待与上游核对
            assert row[4] == "org_reclaim"
            assert row[5]
        finally:
            _cleanup(repo_key)
            with db_lock:
                c = db.cursor()
                c.execute("DELETE FROM org_member WHERE org_id=?", (org["id"],))
                c.execute("DELETE FROM organization WHERE id=?", (org["id"],))
                db.commit()

    def test_binding_projection_carries_host_status(self):
        from src.domains.mgmt.user.org_db import get_managed_repo_binding
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, host_status="webhook_pending")
            binding = get_managed_repo_binding(repo_key)
            assert binding["webhook_id"] == 321
            assert binding["host_status"] == "webhook_pending"
        finally:
            _cleanup(repo_key)

    def test_pending_binding_is_not_ready(self):
        from src.domains.mgmt.org_provision import _binding_hook_ready
        assert _binding_hook_ready({"webhook_id": 321, "host_status": ""}) is True
        assert _binding_hook_ready(
            {"webhook_id": 321, "host_status": "webhook_pending"}) is False
        assert _binding_hook_ready({"webhook_id": 0, "host_status": ""}) is False


def _hcfg(find_fn, *, setup=None):
    return {
        "bot_token": "",
        "bot_username": "",
        "find_webhook": find_fn,
        "remove_webhook": lambda *a, **k: True,
        "setup_webhook": setup or (lambda *a, **k: 999),
        "setup_webhook_kwargs": lambda secret, wh_token, use_b: {"webhook_secret": secret},
        "db_token_field": "gitcode_webhook_token",
        "db_bot_token_field": "bot_gitcode_token",
        "webhook_dialect": "gitee_v5",
    }


class TestFailureReconcile:
    def _run(self, repo_key, find_fn, *, reason="upstream 5xx"):
        from unittest.mock import patch

        from src.domains.mgmt.user import webhook_alignment as wa
        with patch("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                   lambda provider: _hcfg(find_fn)):
            return wa.reconcile_after_host_failure(
                repo_key, token="tok", reason=reason,
                webhook_url="https://grape.example.com/webhook/gitcode")

    def test_existing_hook_reused_keeps_scene_and_secret(self):
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=0, secret="s3cret",
                      dev_scene="scene-a", bot_username="grape_bot")
            out = self._run(repo_key, lambda *a: 321)
            assert out["action"] == "reused"
            row = _row(repo_key)
            assert row[0] == 321
            assert _secret(repo_key) == "s3cret"
            assert row[3] == "webhook_pending"
            assert row[4] == "webhook_reconcile"
            assert "upstream 5xx" in row[5]
            assert row[6] == "scene-a"
            assert row[7] == "grape_bot"
        finally:
            _cleanup(repo_key)

    def test_confirmed_missing_clears_id_and_keeps_secret(self):
        # 契约：finder 返回 None = 已读到完整 hooks 列表且确认无匹配 →
        # 只清 webhook_id，密钥/场景/bot 标识保留为可恢复副本。
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret",
                      dev_scene="scene-a", bot_username="grape_bot")
            out = self._run(repo_key, lambda *a: None)
            assert out["action"] == "missing"
            row = _row(repo_key)
            assert row[0] == 0
            assert _secret(repo_key) == "s3cret"
            assert row[6] == "scene-a"
            assert row[7] == "grape_bot"
            assert row[3] == "webhook_missing"
            assert row[4] == "webhook_reconcile_missing"
            assert "upstream 5xx" in row[5]
        finally:
            _cleanup(repo_key)

    def test_find_uncertain_keeps_credentials_and_status(self):
        from src.domains.mgmt.user.repo_manager import WebhookLookupUncertain
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret",
                      host_status="webhook_missing")
            def _uncertain(*a):
                raise WebhookLookupUncertain(
                    "empty hooks list (token may lack hooks scope)")
            out = self._run(repo_key, _uncertain)
            assert out["action"] == "unknown"
            row = _row(repo_key)
            assert row[0] == 321
            assert _secret(repo_key) == "s3cret"
            assert row[3] == "webhook_missing"
        finally:
            _cleanup(repo_key)

    def test_no_token_skips_without_touching_row(self):
        from src.domains.mgmt.user import webhook_alignment as wa
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret")
            out = wa.reconcile_after_host_failure(repo_key, token="")
            assert out["action"] == "skipped_no_token"
            row = _row(repo_key)
            assert row[0] == 321
            assert _secret(repo_key) == "s3cret"
        finally:
            _cleanup(repo_key)

    def test_cooldown_skips_second_call(self):
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=0)
            calls = {"n": 0}

            def _find(*a):
                calls["n"] += 1
                return 321

            first = self._run(repo_key, _find)
            second = self._run(repo_key, _find)
            assert first["action"] == "reused"
            assert second["action"] == "cooled"
            assert calls["n"] == 1
        finally:
            _cleanup(repo_key)


class TestFinderTriStateContract:
    """真实 finder 契约：命中=int，确认无=None，无法判定=抛错。"""

    def test_generic_finder_contract(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm

        monkeypatch.setattr(rm, "_req", lambda *a, **k: [
            {"id": 7, "url": "https://wh"}])
        assert rm.find_existing_webhook("tok", "o", "r", "https://wh") == 7

        monkeypatch.setattr(rm, "_req", lambda *a, **k: [
            {"id": 7, "url": "https://other"}])
        assert rm.find_existing_webhook("tok", "o", "r", "https://wh") is None

        monkeypatch.setattr(rm, "_req", lambda *a, **k: [])
        # 空列表 = 确认无匹配（权限不足以 401/403 抛出，不折成空列表）
        assert rm.find_existing_webhook("tok", "o", "r", "https://wh") is None

        monkeypatch.setattr(rm, "_req", lambda *a, **k: {"error": "x"})
        with pytest.raises(rm.WebhookLookupUncertain):
            rm.find_existing_webhook("tok", "o", "r", "https://wh")

        def _forbidden(*a, **k):
            raise RuntimeError("GitCode API GET /hooks failed (403)")

        monkeypatch.setattr(rm, "_req", _forbidden)
        with pytest.raises(RuntimeError):
            rm.find_existing_webhook("tok", "o", "r", "https://wh")

        monkeypatch.setattr("time.sleep", lambda s: None)

        def _rate(*a, **k):
            raise RuntimeError("GitCode API GET /hooks failed (429)")

        monkeypatch.setattr(rm, "_req", _rate)
        with pytest.raises(rm.WebhookLookupUncertain):
            rm.find_existing_webhook("tok", "o", "r", "https://wh", _retries=2)

    def test_github_finder_contract(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm

        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: [
            {"id": 8, "config": {"url": "https://wh"}}])
        assert rm.find_existing_github_webhook(
            "tok", "o", "r", "https://wh") == 8

        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: [
            {"id": 8, "config": {"url": "https://other"}}])
        assert rm.find_existing_github_webhook(
            "tok", "o", "r", "https://wh") is None

        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: [])
        # GitHub 权限不足返回 403/404 而非空列表，空列表即确认无 hook。
        assert rm.find_existing_github_webhook(
            "tok", "o", "r", "https://wh") is None

        def _boom(*a, **k):
            raise RuntimeError("GitHub API GET /hooks failed (403)")

        monkeypatch.setattr(rm, "_github_req", _boom)
        with pytest.raises(RuntimeError):
            rm.find_existing_github_webhook("tok", "o", "r", "https://wh")

    def test_gitlab_finder_contract(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm
        from src.kernel import vcs_gitlab_hooks as gl

        monkeypatch.setattr(gl, "_request", lambda *a, **k: {"error": "x"})
        with pytest.raises(RuntimeError):
            gl.find_hook("https://gl", "tok", "o", "r", "https://wh")

        monkeypatch.setattr(gl, "_request", lambda *a, **k: [])
        assert gl.find_hook("https://gl", "tok", "o", "r", "https://wh") is None

        monkeypatch.setattr(gl, "_request", lambda *a, **k: [
            {"id": 9, "url": "https://wh"}])
        assert rm.find_existing_gitlab_webhook(
            "tok", "o", "r", "https://wh", api_base="https://gl") == 9

        def _boom(*a, **k):
            raise RuntimeError("GitLab API GET /hooks failed (500)")

        monkeypatch.setattr(gl, "_request", _boom)
        with pytest.raises(RuntimeError):
            rm.find_existing_gitlab_webhook(
                "tok", "o", "r", "https://wh", api_base="https://gl")

    def test_reconcile_with_real_finder_distinguishes_three_states(self, monkeypatch):
        from functools import partial
        from unittest.mock import patch

        from src.domains.mgmt.user import repo_manager as rm
        from src.domains.mgmt.user import webhook_alignment as wa

        owner, repo_key = _new_repo()
        try:
            real_find = partial(rm.find_existing_webhook, api_base="https://gitcode.com")

            def _run():
                wa._FAILURE_RECONCILE_AT.clear()
                with patch("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                           lambda provider: {**_hcfg(real_find),
                                             "webhook_dialect": "gitee_v5"}):
                    return wa.reconcile_after_host_failure(
                        repo_key, token="tok",
                        webhook_url="https://grape.example.com/webhook/gitcode")

            monkeypatch.setattr(rm, "_req", lambda *a, **k: [])
            _seed_row(repo_key, webhook_id=321, secret="s3cret")
            out = _run()
            # 空列表：读到完整列表且无匹配 = 确认不存在（首次托管/删净后常态）
            assert out["action"] == "missing"
            assert _row(repo_key)[0] == 0
            assert _secret(repo_key) == "s3cret"

            _seed_row(repo_key, webhook_id=321, secret="s3cret")
            monkeypatch.setattr(rm, "_req", lambda *a, **k: {"error": "x"})
            out = _run()
            # 非列表响应无法判定 = unknown，凭据保持
            assert out["action"] == "unknown"
            assert _row(repo_key)[0] == 321
            assert _secret(repo_key) == "s3cret"

            monkeypatch.setattr(rm, "_req", lambda *a, **k: [
                {"id": 1, "url": "https://other"}])
            out = _run()
            assert out["action"] == "missing"
            assert _row(repo_key)[0] == 0
            assert _secret(repo_key) == "s3cret"

            monkeypatch.setattr(rm, "_req", lambda *a, **k: [
                {"id": 555, "url": "https://grape.example.com/webhook/gitcode"}])
            out = _run()
            assert out["action"] == "reused"
            assert _row(repo_key)[0] == 555
        finally:
            _cleanup(repo_key)


class TestOrgAdminOverride:
    def _seed_org(self, role: str):
        from src.domains.mgmt.user.org_db import add_org_member, create_org
        org = create_org(name="i7632", slug=f"i7632-{uuid.uuid4().hex[:8]}",
                         owner_id="i7632-owner-uid")
        add_org_member(org["id"], "i7632-admin-uid", role=role)
        return org["id"]

    def _drop_org(self, org_id: str):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM organization WHERE id=?", (org_id,))
            db.commit()

    def test_org_admin_passes_host_owner_conflict(self):
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("admin")
        try:
            _seed_row(repo_key, webhook_id=321, org_id=org_id,
                      host_user_id="i7632-owner-uid")
            _host_owner_conflict(repo_key, {"id": "i7632-admin-uid"})
        finally:
            _cleanup(repo_key)
            self._drop_org(org_id)

    def test_plain_member_is_rejected(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("member")
        try:
            _seed_row(repo_key, webhook_id=321, org_id=org_id,
                      host_user_id="i7632-owner-uid")
            with pytest.raises(HTTPException) as ei:
                _host_owner_conflict(repo_key, {"id": "i7632-admin-uid"})
            assert ei.value.status_code == 403
        finally:
            _cleanup(repo_key)
            self._drop_org(org_id)

    def test_other_org_still_rejected(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("admin")
        other_org = self._seed_org("owner")
        try:
            _seed_row(repo_key, webhook_id=321, org_id=org_id,
                      host_user_id="i7632-owner-uid")
            with pytest.raises(HTTPException) as ei:
                _host_owner_conflict(repo_key, {"id": "i7632-admin-uid"},
                                     org_id=other_org)
            assert ei.value.status_code == 403
        finally:
            _cleanup(repo_key)
            self._drop_org(org_id)
            self._drop_org(other_org)


class TestPostFailureReconcileHelper:
    def test_helper_swallows_errors(self):
        from src.domains.mgmt.routes.repos import _post_failure_reconcile
        # 平台卡取不到 / 无契约实现时必须吞错，不影响失败响应主链
        _post_failure_reconcile("gitcode:no-such-owner/no-such-repo", "gitcode",
                                "no-such-owner", "no-such-repo", "", "",
                                "boom")

class TestAlignFailureExitReconciled:
    """对齐/重建失败出口不得据本地推断清凭据（Issue #7632 根因收口）。

    形态：删旧返回 404（我们记的 id 不在）+ 建新 422（上游已有同 URL hook）。
    旧实现按 ``removed`` 直接清空本地记录 → 上游仍在、本地为空，永久发散。
    """

    def _row(self, repo_key):
        from src.domains.mgmt.user import webhook_alignment as wa
        owner, repo = repo_key.split(":", 1)[1].split("/", 1)
        return {"repo_key": repo_key, "provider": "gitcode", "owner": owner,
                "repo": repo, "hook_id": 0, "cfg": _hcfg(lambda *a: None)}

    def _run_align(self, repo_key, *, find_fn, seed_hook_id=0, secret="s3cret"):
        from unittest.mock import patch

        from src.domains.mgmt.user import webhook_alignment as wa
        from src.domains.mgmt.user.repo_manager import HookBuildError

        wa._FAILURE_RECONCILE_AT.clear()
        _seed_row(repo_key, webhook_id=seed_hook_id, secret=secret,
                  dev_scene="scene-a", bot_username="grape_bot")
        row = self._row(repo_key)
        row["hook_id"] = seed_hook_id

        def _boom(*a, **k):
            raise HookBuildError(RuntimeError("POST /hooks failed (422): same url exists"),
                                 True)

        with patch("src.domains.mgmt.user.repo_manager.build_repo_webhook_with_candidates",
                   _boom), \
             patch("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                   lambda provider: _hcfg(find_fn)), \
             patch("src.domains.mgmt.user.db._rebuild_webhook_url_for_provider",
                   lambda authority, provider: "https://grape.example.com/webhook/gitcode"):
            return wa._align_one(row, "https://grape.example.com",
                                 lambda repo_key: [("bot", "tok")])

    def test_same_url_hook_still_upstream_is_reused(self):
        owner, repo_key = _new_repo()
        try:
            out = self._run_align(repo_key, find_fn=lambda *a: 321)
            assert out["action"] == "webhook_pending"
            row = _row(repo_key)
            assert row[0] == 321                    # 复用写回，不再清 0
            assert _secret(repo_key) == "s3cret"
            assert row[6] == "scene-a"              # 场景不被清
            assert row[7] == "grape_bot"            # bot 用户名不被清
            assert row[3] == "webhook_pending"
        finally:
            _cleanup(repo_key)

    def test_confirmed_missing_clears_id_and_keeps_secret(self):
        owner, repo_key = _new_repo()
        try:
            self._run_align(repo_key, find_fn=lambda *a: None, seed_hook_id=321)
            row = _row(repo_key)
            assert row[0] == 0                      # 确认不存在：只清 hook id
            assert _secret(repo_key) == "s3cret"    # 密钥留作可恢复副本
            assert row[6] == "scene-a"
            assert row[7] == "grape_bot"
            assert row[3] == "webhook_missing"
            assert row[4] == "webhook_reconcile_missing"
        finally:
            _cleanup(repo_key)

    def test_unverifiable_keeps_credentials_untouched(self):
        from src.domains.mgmt.user.repo_manager import WebhookLookupUncertain
        owner, repo_key = _new_repo()
        try:
            def _raise(*a):
                raise WebhookLookupUncertain(
                    "GitCode API GET /hooks failed (504)")
            self._run_align(repo_key, find_fn=_raise, seed_hook_id=321)
            row = _row(repo_key)
            assert row[0] == 321                    # 判不了就不动
            assert _secret(repo_key) == "s3cret"
            assert row[3] == "webhook_pending"      # 失败态保留
        finally:
            _cleanup(repo_key)

    def test_no_candidate_token_skips_without_touching(self):
        from src.domains.mgmt.user import webhook_alignment as wa
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret")
            assert wa._reconcile_after_failed_build(
                repo_key, owner, "repo", [("bot", "")],
                "https://grape.example.com/webhook/gitcode", "boom") == "skipped_no_token"
            row = _row(repo_key)
            assert row[0] == 321
            assert _secret(repo_key) == "s3cret"
        finally:
            _cleanup(repo_key)


class TestReconcileCandidateFallback:
    """对账要换令牌再试：建 hook 失败往往就是第一把令牌无 hooks 权限。"""

    def test_second_candidate_token_wins(self):
        from unittest.mock import patch

        from src.domains.mgmt.user import webhook_alignment as wa
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=0, secret="s3cret")
            wa._FAILURE_RECONCILE_AT.clear()
            seen = []

            def _find(token, *a):
                seen.append(token)
                if token == "bad":
                    raise RuntimeError("403 Forbidden - Unauthorized access")
                return 321

            with patch("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                       lambda provider: _hcfg(_find)):
                action = wa._reconcile_after_failed_build(
                    repo_key, owner, "repo",
                    [("bot", "bad"), ("owner", "good")],
                    "https://grape.example.com/webhook/gitcode", "boom")
            assert action == "reused"
            assert seen == ["bad", "good"]
            assert _row(repo_key)[0] == 321
        finally:
            _cleanup(repo_key)


class TestRcInvalidateKeepsSecret:
    """rc 失效清理不得清 webhook_secret（复审第 1 条）。"""

    def test_invalidate_keeps_secret_by_default(self):
        from src.domains.mgmt.user.repo_manager import invalidate_repo_bot_credentials
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret")
            invalidate_repo_bot_credentials(repo_key, "gitcode",
                                            reason="test-invalid", revoke_token=False)
            assert _secret(repo_key) == "s3cret"      # 密钥保留
            assert _row(repo_key)[0] == 321
        finally:
            _cleanup(repo_key)

    def test_explicit_clear_secret_still_works(self):
        from src.domains.mgmt.user.repo_manager import invalidate_repo_bot_credentials
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret")
            invalidate_repo_bot_credentials(repo_key, "gitcode", reason="test",
                                            clear_webhook_secret=True,
                                            revoke_token=False)
            assert _secret(repo_key) == ""
        finally:
            _cleanup(repo_key)


class TestOrgOverrideWithEmptyRowOrg:
    """组织管理员放行只认**DB 已记录的归属**（复审定稿，宁可少放不可错放）。

    归属证据二选一：托管行 ``org_id`` 非空；或 ``organization.org_repo_key`` 指向本仓
    （组织创建时登记的载体仓，org_provision 回收→重托管靠它）。两者都没有的孤儿行
    一律 403；请求体自报 org_id / namespace 不作证据。
    """

    def _seed_org(self, uid, role, *, namespace="", is_personal=0, carrier_repo=""):
        from src.domains.mgmt.user.org_db import add_org_member, create_org
        extra = {}
        if namespace:
            extra["org_repo_owner"] = namespace
        if carrier_repo:
            extra["org_repo_key"] = carrier_repo
        org = create_org(name="i7632b", slug=f"i7632b-{uuid.uuid4().hex[:8]}",
                         owner_id="i7632b-owner", is_personal=is_personal,
                         extra_fields=extra or None)
        add_org_member(org["id"], uid, role=role)
        return org["id"]

    def _drop(self, org_id):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM org_member WHERE org_id=?", (org_id,))
            c.execute("DELETE FROM organization WHERE id=?", (org_id,))
            db.commit()

    def test_admin_of_namespace_org_cannot_take_over_orphan_row(self):
        """孤儿行（行内 org_id=''、组织也未登记该仓）：只有 namespace 不算归属，403。"""
        from fastapi import HTTPException
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("i7632b-admin", "admin", namespace=owner)
        try:
            _seed_row(repo_key, webhook_id=321, org_id="", host_user_id="old-host")
            with pytest.raises(HTTPException) as ei:
                _host_owner_conflict(repo_key, {"id": "i7632b-admin"}, org_id=org_id)
            assert ei.value.status_code == 403
        finally:
            _cleanup(repo_key)
            self._drop(org_id)

    def test_admin_of_carrier_org_passes_orphan_row(self):
        """organization.org_repo_key 指向本仓（DB 已记录归属）：该组织管理员放行。

        这保住 org_provision「归属回收 → 重托管」路径；与请求体 org_id 无关。
        """
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("i7632b-admin5", "admin", carrier_repo=repo_key)
        try:
            _seed_row(repo_key, webhook_id=321, org_id="", host_user_id="old-host")
            _host_owner_conflict(repo_key, {"id": "i7632b-admin5"})
        finally:
            _cleanup(repo_key)
            self._drop(org_id)

    def test_member_of_carrier_org_still_rejected(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("i7632b-member5", "member", carrier_repo=repo_key)
        try:
            _seed_row(repo_key, webhook_id=321, org_id="", host_user_id="old-host")
            with pytest.raises(HTTPException) as ei:
                _host_owner_conflict(repo_key, {"id": "i7632b-member5"})
            assert ei.value.status_code == 403
        finally:
            _cleanup(repo_key)
            self._drop(org_id)

    def test_admin_of_other_namespace_cannot_take_over(self):
        """跨组织管理员（org_repo_owner ≠ repo owner）必须仍被 403 拦住。"""
        from fastapi import HTTPException
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("i7632b-admin2", "admin", namespace="someone-else")
        try:
            _seed_row(repo_key, webhook_id=321, org_id="", host_user_id="old-host")
            with pytest.raises(HTTPException) as ei:
                _host_owner_conflict(repo_key, {"id": "i7632b-admin2"}, org_id=org_id)
            assert ei.value.status_code == 403
        finally:
            _cleanup(repo_key)
            self._drop(org_id)

    def test_admin_of_personal_org_cannot_take_over(self):
        """个人空间没有独立 namespace，不得用它接管他人托管仓（孤儿行同理 403）。"""
        from fastapi import HTTPException
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("i7632b-admin3", "admin", namespace=owner, is_personal=1)
        try:
            _seed_row(repo_key, webhook_id=321, org_id="", host_user_id="old-host")
            with pytest.raises(HTTPException) as ei:
                _host_owner_conflict(repo_key, {"id": "i7632b-admin3"}, org_id=org_id)
            assert ei.value.status_code == 403
        finally:
            _cleanup(repo_key)
            self._drop(org_id)

    def test_admin_of_recorded_row_org_passes(self):
        """行内 org_id 已登记归属：该组织 owner/admin 放行（唯一放行口径）。"""
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("i7632b-admin4", "admin", namespace="")
        try:
            _seed_row(repo_key, webhook_id=321, org_id=org_id, host_user_id="old-host")
            _host_owner_conflict(repo_key, {"id": "i7632b-admin4"})
        finally:
            _cleanup(repo_key)
            self._drop(org_id)

    def test_member_of_target_org_still_rejected(self):
        from fastapi import HTTPException
        from src.domains.mgmt.routes.repos import _host_owner_conflict
        owner, repo_key = _new_repo()
        org_id = self._seed_org("i7632b-member", "member", namespace=owner)
        try:
            _seed_row(repo_key, webhook_id=321, org_id="", host_user_id="old-host")
            with pytest.raises(HTTPException) as ei:
                _host_owner_conflict(repo_key, {"id": "i7632b-member"}, org_id=org_id)
            assert ei.value.status_code == 403
        finally:
            _cleanup(repo_key)
            self._drop(org_id)


class TestBatchBindingCarriesHostStatus:
    """批量能力投影必须带 host_status，与单条同口径（复审第 3 条）。"""

    def test_many_projection_has_host_status(self):
        from src.domains.mgmt.user.org_db import get_managed_repo_bindings
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, host_status="webhook_pending")
            out = get_managed_repo_bindings([repo_key])
            assert out[repo_key]["host_status"] == "webhook_pending"
        finally:
            _cleanup(repo_key)


class TestReconcileRestoresSecret:
    """上游 hook 在、本地密钥为空时，v5 回读上游 password 并写回（复审第 6 条）。"""

    def test_secret_restored_from_upstream(self):
        from unittest.mock import patch

        from src.domains.mgmt.user import webhook_alignment as wa
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="")   # 现场：密钥已被清空
            wa._FAILURE_RECONCILE_AT.clear()
            cfg = _hcfg(lambda *a: 321)
            cfg["read_webhook_password"] = lambda *a: "upstream-secret"
            with patch("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                       lambda provider: cfg):
                out = wa.reconcile_after_host_failure(
                    repo_key, token="tok", webhook_url="https://grape.example.com/webhook/gitcode")
            assert out["action"] == "reused"
            assert _secret(repo_key) == "upstream-secret"
        finally:
            _cleanup(repo_key)

    def test_secret_unreadable_stays_empty_and_says_so(self):
        from unittest.mock import patch

        from src.domains.mgmt.user import webhook_alignment as wa
        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="")
            wa._FAILURE_RECONCILE_AT.clear()
            cfg = _hcfg(lambda *a: 321)          # 无 read_webhook_password 能力
            with patch("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                       lambda provider: cfg):
                out = wa.reconcile_after_host_failure(
                    repo_key, token="tok", webhook_url="https://grape.example.com/webhook/gitcode")
            assert out["action"] == "reused"
            assert _secret(repo_key) == ""
            assert "回读验签密钥" not in (_row(repo_key)[5] or "")
        finally:
            _cleanup(repo_key)


class TestFastPathClearsPendingAfterSuccess:
    """回收后快路径成功必须清 pending（复审第 7 条）。"""

    def test_fast_write_clears_host_status(self):
        from unittest.mock import patch

        from src.domains.mgmt import org_provision as op
        owner, repo_key = _new_repo()
        calls = []
        try:
            _seed_row(repo_key, webhook_id=0, host_status="webhook_pending", org_id="org-x")
            ctx = {
                "hcfg": {"setup_webhook": lambda *a, **k: 777,
                         "setup_webhook_kwargs": lambda *a, **k: {},
                         "db_token_field": "gitcode_webhook_token",
                         "db_bot_token_field": "bot_gitcode_token"},
                "owner": owner, "name": "repo",
                "webhook_url": "https://grape.example.com/webhook/gitcode",
                "bot_token": "", "bot_user": "", "bound_org_id": "org-x",
                "host_user": {"id": "u1"},
            }
            with patch.object(op, "_bind_org_repo", lambda *a, **k: None), \
                 patch("src.domains.mgmt.user.db.set_host_status",
                       lambda rk, st="", step="", err="": calls.append((rk, st))), \
                 patch("src.api.onboarding.cleanup_stale_repo_data", lambda *a, **k: None), \
                 patch("src.api.session_store.ensure_default_agent_sessions", lambda *a, **k: None), \
                 patch("src.domains.mgmt.user.db.mark_user_repo_join", lambda *a, **k: None), \
                 patch("src.domains.mgmt.user.db.invalidate_user_repos", lambda *a, **k: None):
                op._org_host_fast_write(ctx, {"id": "org-x"}, repo_key, False, True, "sec", "tok")
            assert (repo_key, "") in calls, calls
        finally:
            _cleanup(repo_key)


class TestCreateAndHostFailureReconciled:
    """创建并托管的失败兜底也要对账（复审第 4 条）。"""

    def test_create_and_host_failure_calls_reconcile(self, monkeypatch):
        from src.domains.mgmt.routes import repos as R

        calls = []
        monkeypatch.setattr(R, "_post_failure_reconcile",
                            lambda *a, **k: calls.append(a))
        monkeypatch.setattr(
            "src.domains.mgmt.routes.repos.get_user_token_for",
            lambda username, user_id=0, provider="": "tok-user")

        class _StubProv:
            def create_repo(self, api_token="", name="", description="", private=False, **kw):
                return {"full_name": "owner/i7632new", "owner": "owner", "name": name}

        monkeypatch.setattr("src.domains.mgmt.vcs.create_provider",
                            lambda provider="": _StubProv())
        monkeypatch.setattr("src.domains.mgmt.user.db.get_webhook_url",
                            lambda: "http://localhost:8080/webhook/gitcode")
        monkeypatch.setattr("src.domains.mgmt.routes.repos._fetch_and_cache",
                            lambda *a, **kw: [])
        monkeypatch.setattr("src.api.session_store.ensure_default_agent_sessions",
                            lambda *a, **kw: None)
        monkeypatch.setattr(R, "_host_after_create_sleep", lambda s: None)

        def _raise(*a, **k):
            raise RuntimeError("GitHub API POST /hooks failed (503): unavailable")

        cfg = {"bot_token": "", "bot_username": "grape_bot",
               "find_webhook": _raise, "setup_webhook": lambda *a, **k: 1,
               "remove_webhook": lambda *a, **k: None,
               "webhook_url_suffix": "/webhook/gitcode",
               "db_token_field": "gitcode_webhook_token",
               "db_bot_token_field": "bot_gitcode_token",
               "setup_webhook_kwargs": lambda secret, token, path_b: {},
               "webhook_dialect": ""}
        monkeypatch.setattr(
            "src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
            lambda provider: cfg)

        body = R.CreateRepoBody(name="i7632new", provider="gitcode", host_after_create=True)
        out = R.create_new_repo(body, {"id": 1, "username": "u7632", "auth_type": "jwt"})
        assert out.get("hosted") is False
        assert calls, "create_new_repo 失败兜底未接对账"
        assert calls[0][0].endswith("/i7632new")
        # 清理本用例写入的登记行
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (calls[0][0],))
            c.execute("DELETE FROM user_repos WHERE repo_key=?", (calls[0][0],))
            db.commit()


class TestZeroHooksScenario:
    """复审回归：仓库当前没有任何 hook（GET /hooks → []）必须被识别为「确认无」。

    首版实现把空列表当 uncertain，导致新建仓/首次托管/真删后修复全部 502。
    """

    def test_zero_hooks_from_real_finder_reconciles_as_missing(self):
        from functools import partial
        from unittest.mock import patch

        from src.domains.mgmt.user import repo_manager as rm

        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret",
                      dev_scene="scene-a", bot_username="grape_bot")
            finder = partial(rm.find_existing_webhook, api_base="https://gitcode.com")
            with patch.object(rm, "_req", lambda *a, **k: []):
                out = TestFailureReconcile()._run(repo_key, finder)
            assert out["action"] == "missing", out
            row = _row(repo_key)
            assert row[0] == 0
            assert _secret(repo_key) == "s3cret"
            assert row[3] == "webhook_missing"
            assert row[6] == "scene-a" and row[7] == "grape_bot"
        finally:
            _cleanup(repo_key)

    def test_github_finder_zero_hooks_is_none_not_raise(self, monkeypatch):
        from src.domains.mgmt.user import repo_manager as rm

        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: [])
        assert rm.find_existing_github_webhook("t", "o", "r", "https://wh") is None
        # 仍保留「无法判定」语义：非列表/权限失败照旧抛。
        monkeypatch.setattr(rm, "_github_req", lambda *a, **k: {"bad": 1})
        with pytest.raises(rm.WebhookLookupUncertain):
            rm.find_existing_github_webhook("t", "o", "r", "https://wh")

    def test_unknown_reconcile_is_cooled_on_single_token_path(self):
        from unittest.mock import patch

        from src.domains.mgmt.user import webhook_alignment as wa

        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret")
            wa._FAILURE_RECONCILE_AT.pop(repo_key, None)

            def _boom(*a, **k):
                raise RuntimeError("GitCode API GET /hooks failed (403)")

            cfg = _hcfg(_boom)
            with patch("src.domains.mgmt.user.repo_manager.get_hosting_provider_config",
                       lambda provider: cfg):
                first = wa.reconcile_after_host_failure(
                    repo_key, token="tok", webhook_url="https://x/webhook/gitcode",
                    cool_unknown=True)
                second = wa.reconcile_after_host_failure(
                    repo_key, token="tok", webhook_url="https://x/webhook/gitcode",
                    cool_unknown=True)
            assert first["action"] == "unknown"
            assert second["action"] == "cooled"
            row = _row(repo_key)
            assert row[0] == 321 and _secret(repo_key) == "s3cret"
        finally:
            from src.domains.mgmt.user import webhook_alignment as wa
            wa._FAILURE_RECONCILE_AT.pop(repo_key, None)
            _cleanup(repo_key)


class TestPendingMarkerDurability:
    """``webhook_pending`` 必须活到下一次成功托管/修复，不得被看板本地刷新清掉。"""

    def test_dashboard_preserves_pending_status_and_diagnostic(self):
        from src.domains.insight.routes.dashboard import _check_host_status

        owner, repo_key = _new_repo()
        try:
            _seed_row(repo_key, webhook_id=321, secret="s3cret",
                      host_status="webhook_pending")
            with db_lock:
                db.cursor().execute(
                    "UPDATE managed_repos SET host_step='webhook_reconcile', "
                    "host_error='上游 hook 仍存在（id=321），待核对' WHERE repo_key=?",
                    (repo_key,))
                db.commit()
            out = _check_host_status(owner, repo_key.split("/", 1)[1], repo_key,
                                     webhook_state="ok")
            assert out == "webhook_pending"
            row = _row(repo_key)
            assert row[3] == "webhook_pending"
            assert row[5] == "上游 hook 仍存在（id=321），待核对"
        finally:
            _cleanup(repo_key)
