import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.runtime import public as rt_public


ORG_A = "110011"
ORG_B = "220022"
USER_ORG = {"id": "u1", "org_id": ORG_A}
USER_PERSONAL = {"id": "u1", "org_id": "0"}



def _with_runtime_creds(monkeypatch, org_to_creds):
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
    assert rt_public.sandbox_provider_ids_visible_to_org("0") is None
    assert rt_public.sandbox_provider_ids_visible_to_org("") is None


def test_scoping_org_without_credentials_is_empty(monkeypatch):
    _with_runtime_creds(monkeypatch, {})
    assert rt_public.sandbox_provider_ids_visible_to_org("440044") == []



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
    out = _call_obs_resource(USER_ORG, monkeypatch)
    assert "providers" not in out, "providers 容量段已按运维视角移除（QA F1 终裁）"
    assert out["rows"] == []


def test_obs_route_returns_no_provider_capacity_personal(monkeypatch):
    out = _call_obs_resource(USER_PERSONAL, monkeypatch)
    assert "providers" not in out


def test_obs_route_rows_still_scoped_to_visible_repos(monkeypatch):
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



def test_obs_and_dashboard_source_do_not_list_provider_capacity():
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
