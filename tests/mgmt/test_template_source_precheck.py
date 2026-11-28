"""「从模板创建」前的模板源仓预检（2026-11-27 上收）。

锁定：
- 源仓**明确**已下线/不存在（PROBE_NOT_FOUND）在建仓**之前**就以 TemplateSourceUnavailable
  拒绝，而不是先建出空仓再折成裸 502；
- 无权限（PROBE_DENIED）与网络类不确定（PROBE_INCONCLUSIVE）都不阻断：预检只拿全局 bot
  token，私有源仓的真实下载可能走另一条凭据链，误拦比漏拦贵（PR #2502 审查）；
- 缺 source_platform 时只有「可读」才认定平台，探测不确定则不猜（审查 O1）；
- 预检必须出线程池（审查 A4），local 模板不预检。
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
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: RM.PROBE_READABLE)
    RM.precheck_template_source(_tpl(), provider="gitcode")


def test_missing_source_repo_rejected():
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(source_repo="", clone_url=""), provider="gitcode")
    assert "source_repo" in str(ei.value)


def test_gone_source_rejected(monkeypatch):
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: RM.PROBE_NOT_FOUND)
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(), provider="gitcode")
    assert "已下线或不存在" in str(ei.value)


def test_forbidden_source_does_not_block(monkeypatch):
    """403 = 预检的 bot 凭据无权，不等于源仓不可用（私有源仓可能另有下载凭据链）。"""
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: RM.PROBE_DENIED)
    RM.precheck_template_source(_tpl(), provider="gitcode")


def test_missing_credentials_for_other_platform_rejected(monkeypatch):
    monkeypatch.setattr(UDB, "get_global_bot_token_for", lambda provider: "")
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: RM.PROBE_READABLE)
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(source_platform="github"), provider="gitcode")
    assert "缺少可用凭据" in str(ei.value)


def test_inconclusive_probe_does_not_block(monkeypatch):
    """网络超时/未知错误——不阻断，交给真实下载环节。"""
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: RM.PROBE_INCONCLUSIVE)
    RM.precheck_template_source(_tpl(), provider="gitcode")


def test_missing_source_platform_found_on_platform(monkeypatch):
    """缺 source_platform 且探测可读 → 认定该平台并放行。"""
    import src.domains.runtime.public as RP
    monkeypatch.setattr(RP, "list_vcs_platforms", lambda: ["gitcode", "github"])
    seen = []

    def _probe(platform, repo):
        seen.append(platform)
        return RM.PROBE_NOT_FOUND if platform == "gitcode" else RM.PROBE_READABLE

    monkeypatch.setattr(RM, "_probe_source_repo", _probe)
    RM.precheck_template_source(_tpl(source_platform=""), provider="gitcode")
    assert seen == ["gitcode", "github"]


def test_missing_source_platform_inconclusive_does_not_guess(monkeypatch):
    """O1 回归：探测不确定时不得按「先探 gitcode」猜平台（会建出空仓）。"""
    import src.domains.runtime.public as RP
    monkeypatch.setattr(RP, "list_vcs_platforms", lambda: ["gitcode", "github"])

    def _probe(platform, repo):
        return RM.PROBE_INCONCLUSIVE

    monkeypatch.setattr(RM, "_probe_source_repo", _probe)
    # 不确定 → 放行且不认定平台（这里只要不抛即可，真实下载会给出真实错误）
    RM.precheck_template_source(_tpl(source_platform=""), provider="gitcode")


def test_missing_source_platform_gone_on_both_rejected(monkeypatch):
    import src.domains.runtime.public as RP
    monkeypatch.setattr(RP, "list_vcs_platforms", lambda: ["gitcode", "github"])
    monkeypatch.setattr(RM, "_probe_source_repo", lambda p, r: RM.PROBE_NOT_FOUND)
    with pytest.raises(RM.TemplateSourceUnavailable) as ei:
        RM.precheck_template_source(_tpl(source_platform=""), provider="gitcode")
    assert "已下线" in str(ei.value)


def test_git_probe_env_is_shared_with_download():
    """O2：探针与真实下载必须用同一份 git env 构造（探针能读 = 下载能读）。"""
    env = RM._git_env()
    assert env.get("GIT_TERMINAL_PROMPT") == "0"
    assert env.get("GIT_ASKPASS") == ""
    # 不再清成极简 env：代理/证书/gitconfig 相关的变量必须仍然在
    assert "PATH" in env
    import inspect
    assert "_git_env()" in inspect.getsource(RM._run_git)


def test_precheck_runs_off_the_event_loop():
    """A4：预检是同步上游调用，必须在 async 路由里出线程池执行。"""
    import inspect

    from src.domains.mgmt.routes import templates as T
    src_code = inspect.getsource(T.create_from_template)
    assert "await asyncio.to_thread(precheck_template_source" in src_code
    assert "\n        precheck_template_source(tpl, provider=provider)\n" not in src_code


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