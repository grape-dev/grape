"""「从模板创建」前的模板源仓预检（2026-11-27 上收）。

锁定：
- 源仓不可用（404/403/缺凭据/缺配置）在建仓**之前**就以 TemplateSourceUnavailable 拒绝，
  而不是先建出空仓再折成裸 502；
- 网络类不确定结果不阻断（fail-open 到真实下载环节）；
- local 模板不预检。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

import src.domains.mgmt.user.db as UDB
import src.domains.mgmt.user.repo_manager as RM


@pytest.fixture(autouse=True)
def _stub_token(monkeypatch):
    monkeypatch.setattr(UDB, "get_global_bot_token_for", lambda provider: "tok")
    yield


def _tpl(**kw):
    base = {"id": "tpl-x", "source": "git",
            "source_platform": "gitcode", "source_repo": "org/demo"}
    base.update(kw)
    return base


def test_ok_source_passes(monkeypatch):
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: 0)
    RM.precheck_template_source(_tpl(), provider="gitcode")


def test_missing_source_repo_rejected():
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(source_repo="", clone_url=""), provider="gitcode")
    assert "source_repo" in str(ei.value)


def test_gone_source_rejected(monkeypatch):
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: 404)
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(), provider="gitcode")
    assert "已下线或不存在" in str(ei.value)


def test_forbidden_source_rejected(monkeypatch):
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: 403)
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(), provider="gitcode")
    assert "无权访问" in str(ei.value)


def test_missing_credentials_for_other_platform_rejected(monkeypatch):
    monkeypatch.setattr(UDB, "get_global_bot_token_for", lambda provider: "")
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: 0)
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(source_platform="github"), provider="gitcode")
    assert "缺少可用凭据" in str(ei.value)


def test_inconclusive_probe_does_not_block(monkeypatch):
    """网络超时/未知错误返回 0 或负值——不阻断，交给真实下载环节。"""
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: 124)
    RM.precheck_template_source(_tpl(), provider="gitcode")


def test_local_template_skipped(monkeypatch):
    def _boom(*a, **k):
        raise AssertionError("local 模板不应探测上游")

    monkeypatch.setattr(RM, "_probe_source_repo", _boom)
    RM.precheck_template_source(_tpl(source="local"), provider="gitcode")


def test_route_maps_unavailable_to_400(monkeypatch):
    """路由层把预检失败翻成 400 TEMPLATE_SOURCE_UNAVAILABLE（可读、可换模板）。"""
    import asyncio
    import types

    from fastapi import HTTPException

    from src.domains.mgmt.routes import templates as T

    def _raise(*a, **k):
        raise RM.TemplateSourceUnavailable("模板源仓已下线或不存在: org/gone")

    monkeypatch.setattr(T, "precheck_template_source", _raise)
    monkeypatch.setattr(T, "_find_template",
                        lambda tid: {"template": {"id": "tpl", "default_repo_name": "demo",
                                                  "source_repo": "org/gone",
                                                  "source_platform": "gitcode"}})
    monkeypatch.setattr(T, "get_user_token_for", lambda *a, **k: "tok")
    import src.api.oauth_token as OT
    monkeypatch.setattr(OT, "with_oauth_token", lambda user, prov, fn: fn("tok"))

    class _Adapter:
        def verify_token(self, token):
            return {"login": "someone"}

        def create_repo(self, *a, **k):
            raise AssertionError("源仓不可用时不应建仓")

    import src.domains.mgmt.vcs as _vcs_mod
    monkeypatch.setattr(_vcs_mod, "create_provider", lambda p: _Adapter())

    body = types.SimpleNamespace(template_id="tpl", provider="github", repo_name="demo",
                                dev_scene="", owner="", private=False)
    user = {"id": "33", "username": "someone", "login_provider": "github"}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(T.create_from_template(body, user=user))
    assert ei.value.status_code == 400
    assert ei.value.detail.get("error_code") == "TEMPLATE_SOURCE_UNAVAILABLE"