# tests/insight/test_issue_4888_provider_org_scoping.py
"""Issue #4888 审查 F1（A9）跨组织授权用例：provider 容量段收窄为运维视角。

QA 第 3 轮终裁（2026-12-02）：obs sandbox-resource 的 `providers` 段与 ops 看板
`sandbox_providers` 段对任意登录用户可见（个人空间走全量哨兵）且**前端零消费者**
——属越权暴露面，按运维视角整体移除（用户裁定方案 X）。本套件锁死：

- 路由不再返回任何 provider 容量字段（providers 段不存在）；
- ops 看板响应不再含 sandbox_providers 键；
- 圈定助手保留（admin 后续接入用），其 org 圈定/个人哨兵/空圈语义由单元锁定；
- 源级守卫：消费链不得再引用全量 provider 列表（防回退）。
"""
import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime import public as rt_public  # noqa: E402


ORG_A = "110011"
ORG_B = "220022"
USER_ORG = {"id": "u1", "org_id": ORG_A}
USER_PERSONAL = {"id": "u1", "org_id": "0"}


# ---------- 助手语义（保留：admin 管理界面后续接入圈定时复用） ----------

def _with_runtime_creds(monkeypatch, org_to_creds):
    """把 runtime_credentials 查询替换成 org_to_creds 映射。"""
    class _Cur:
        def __init__(self):
            self._rows = []

        def execute(self, sql, params=()):
            self._rows = [(str(cid),) for cid in org_to_creds.get(str(params[0]), ())]

        def fetchall(self):
            return list(self._rows)

    class _Ctx:
        def __enter__(self):
            return _Cur()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(rt_public, "_any_cursor", lambda: _Ctx())


@pytest.fixture()
def cred_map(monkeypatch):
    """org A 凭据(901)绑 provider pa1；org B 凭据(903)绑 pb1；全局凭据(900)绑 pg1。"""
    import src.domains.mgmt.public as mgmt_public

    _with_runtime_creds(monkeypatch, {ORG_A: ("901",), ORG_B: ("903",)})
    monkeypatch.setattr(mgmt_public, "sandbox_providers_all",
                        lambda: [("pa1", "cubesandbox", 1), ("pb1", "cubesandbox", 1),
                                 ("pg1", "cubesandbox", 1)])
    monkeypatch.setattr(mgmt_public, "sandbox_provider_credential_ids",
                        lambda ids: {"pa1": "901", "pb1": "903", "pg1": "900"})
    yield


def test_scoping_returns_only_org_bound_providers(cred_map):
    assert rt_public.sandbox_provider_ids_visible_to_org(ORG_A) == ["pa1"]
    assert rt_public.sandbox_provider_ids_visible_to_org(ORG_B) == ["pb1"]


def test_scoping_personal_org_is_none_sentinel(cred_map):
    """个人空间 → None 哨兵（助手语义保留；消费链已不再走全量分支）。"""
    assert rt_public.sandbox_provider_ids_visible_to_org("0") is None
    assert rt_public.sandbox_provider_ids_visible_to_org("") is None


def test_scoping_org_without_credentials_is_empty(monkeypatch):
    """真实组织无任何凭据 → 空列表（不得 None 回全量、不得含他组织 provider）。"""
    _with_runtime_creds(monkeypatch, {})
    assert rt_public.sandbox_provider_ids_visible_to_org("440044") == []


# ---------- F1 终裁：路由不再暴露 provider 容量（运维视角收窄） ----------

def _call_obs_resource(user, monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    from src.domains.insight.observability import overview as ov
    import src.domains.insight.routes.observability as obs_rt

    monkeypatch.setattr(ov, "visible_repo_keys", lambda u: [])
    monkeypatch.setattr(rt_public, "alerts_sandbox_resource_metrics", lambda cutoff: [])
    monkeypatch.setattr(mgmt_public, "is_org_personal",
                        lambda oid: str(oid or "") in ("", "0"))
    return obs_rt.obs_sandbox_resource(300, "", user=user)


def test_obs_route_returns_no_provider_capacity_org_member(monkeypatch):
    """团队用户：响应不得含任何 provider 容量字段（providers 段已移除）。"""
    out = _call_obs_resource(USER_ORG, monkeypatch)
    assert "providers" not in out, "providers 容量段已按运维视角移除（QA F1 终裁）"
    assert out["rows"] == []


def test_obs_route_returns_no_provider_capacity_personal(monkeypatch):
    """个人空间：同样不得含 provider 容量（原全量哨兵是越权根因）。"""
    out = _call_obs_resource(USER_PERSONAL, monkeypatch)
    assert "providers" not in out


def test_obs_route_rows_still_scoped_to_visible_repos(monkeypatch):
    """rows（自己仓库的回队指标）保留，且仍按调用者可见仓库过滤。"""
    import src.domains.mgmt.public as mgmt_public
    from src.domains.insight.observability import overview as ov
    import src.domains.insight.routes.observability as obs_rt

    monkeypatch.setattr(ov, "visible_repo_keys",
                        lambda u: ["gitcode:org/alert-mine"])
    monkeypatch.setattr(
        rt_public, "alerts_sandbox_resource_metrics",
        lambda cutoff: [("gitcode:org/alert-mine", "throttled", "p1", 2, 2, 0),
                        ("gitcode:org/theirs", "throttled", "p9", 5, 5, 0)])
    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda oid: True)
    out = obs_rt.obs_sandbox_resource(300, "", user=USER_ORG)
    assert [r["repo_key"] for r in out["rows"]] == ["gitcode:org/alert-mine"], \
        "他人仓库的回队指标不得出现在 rows（可见仓库过滤保留）"


# ---------- 源级守卫：消费链不得再引用全量 provider 容量 ----------

def test_obs_and_dashboard_source_do_not_list_provider_capacity():
    """防回退：两个消费链的源码不得再调用全量 provider 列表/容量 snapshot。"""
    import src.domains.insight.routes.dashboard as dash
    import src.domains.insight.routes.observability as obs_rt

    for fn in (obs_rt.obs_sandbox_resource, dash.get_ops_overview):
        src = inspect.getsource(fn)
        assert "sandbox_provider_active_max" not in src, (
            f"{fn.__name__} 不得回引全量 provider 列表（QA F1 终裁：运维视角收窄）")
        assert "sandbox_provider_capacity_snapshot" not in src, (
            f"{fn.__name__} 不得回引容量快照（QA F1 终裁：运维视角收窄）")


def test_dashboard_response_has_no_sandbox_providers_key():
    import src.domains.insight.routes.dashboard as dash

    src = inspect.getsource(dash.get_ops_overview)
    assert '"sandbox_providers"' not in src, \
        "ops 看板响应不得再下发 sandbox_providers 键（QA F1 终裁）"
