"""后台「Provider / Worker」页：未绑定 Provider 的本机 Worker 也要列出来。

私有化单机部署不配云沙箱 Provider（没有云端沙箱服务可连），任务在本机 Worker 上用 bwrap
跑；这类 worker 只存在于 `runtime_credentials`，不在 `grape_t_sandbox_provider_workers` 里。
清单原来只从后者反查 worker，于是页面永远显示「0 个 Worker」——库里明明有 active 执行器。
"""

from __future__ import annotations

from datetime import datetime, timezone

from src.domains.mgmt.admin import sandbox_providers as sp


def _cred(cid: int, **kw) -> dict:
    base = {
        "id": cid,
        "name": f"worker-{cid}",
        "device_name": f"device-{cid}",
        "scope": "global",
        "cred_type": "worker",
        "platform": "",
        "status": "active",
        "last_seen_at": datetime.now(timezone.utc).isoformat(),
    }
    base.update(kw)
    return base


def _cred_map(*creds: dict) -> dict[int, dict]:
    return {int(c["id"]): c for c in creds}


def test_unbound_global_workers_are_listed():
    out = sp._inventory_unbound_workers(
        [], _cred_map(_cred(8), _cred(11)), {}, True)

    assert [w["credential_id"] for w in out] == [8, 11]
    for w in out:
        assert w["unbound"] is True
        assert w["provider_id"] == ""
        assert w["platform"] == sp.UNBOUND_WORKER_PLATFORM
        assert w["role"] == sp.UNBOUND_WORKER_ROLE
        assert w["orphan"] is False
        assert w["credential_ref_state"] == "ok"


def test_worker_already_bound_to_a_provider_is_not_duplicated():
    providers = [{"provider_id": "p1", "workers": [{"credential_id": 8}],
                  "platform": "cubesandbox"}]

    out = sp._inventory_unbound_workers(
        providers, _cred_map(_cred(8), _cred(11)), {}, True)

    assert [w["credential_id"] for w in out] == [11]


def test_repo_scoped_credential_is_not_a_global_worker():
    out = sp._inventory_unbound_workers(
        [], _cred_map(_cred(8, scope="repo"), _cred(9, scope="user")), {}, True)

    assert out == []


def test_non_worker_credential_type_is_excluded():
    out = sp._inventory_unbound_workers(
        [], _cred_map(_cred(8, cred_type="sandbox"), _cred(9, cred_type="worker")), {}, True)

    assert [w["credential_id"] for w in out] == [9]


def test_blank_cred_type_falls_back_to_worker():
    """老库没有 cred_type 列时 list_runtime_credentials 回填空串，按 worker 处理。"""
    out = sp._inventory_unbound_workers([], _cred_map(_cred(8, cred_type="")), {}, True)

    assert [w["credential_id"] for w in out] == [8]


def test_runtime_unavailable_lists_nothing():
    """runtime 域不可用时不能凭空虚报 worker——宁可空列表，也不给假数据。"""
    assert sp._inventory_unbound_workers([], _cred_map(_cred(8)), {}, False) == []


def test_online_engines_is_carried_over():
    out = sp._inventory_unbound_workers([], _cred_map(_cred(11)), {11: 2}, True)

    assert out[0]["online_engines"] == 2
    assert out[0]["active_sandboxes"] == 0


def test_runtime_enrichment_reads_credentials_without_any_provider(monkeypatch):
    """一个 Provider 都没有时，凭据表与在线引擎数照样要读。

    原来整段 enrich 裹在 `if pids:` 里，于是无 Provider 的部署 `cred_map` 恒空，
    未绑定 Worker 清单跟着空掉——私有化单机部署正好踩这个。
    """
    from src.domains.contracts import runtime_credentials_contract as rcc
    from src.domains.contracts import sandbox_jobs_contract as sjc

    monkeypatch.setattr(rcc, "list_runtime_credentials", lambda *_a, **_k: [_cred(11)])
    monkeypatch.setattr(sjc, "count_online_engines_by_credential", lambda *_a, **_k: {11: 2})

    enrich = sp._inventory_runtime_enrichment([], [])

    assert enrich["runtime_ok"] is True
    assert list(enrich["cred_map"]) == [11]
    assert enrich["online"] == {11: 2}


def test_inventory_endpoint_merges_unbound_workers(monkeypatch):
    """接线检查：`admin_list_sandbox_inventory` 必须把未绑定 worker 并进 `workers`。"""
    cred = _cred(11, name="grape-server-worker", device_name="grape-111")

    class _Cursor:
        def execute(self, *_a, **_k):
            return None

        def fetchall(self):
            return []

    class _Ctx:
        def __enter__(self):
            return _Cursor()

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(
        "src.kernel.db_registry.cursor_for", lambda *_a, **_k: _Ctx())
    monkeypatch.setattr(sp, "_inventory_provider_payloads", lambda _c, _q: [])
    monkeypatch.setattr(sp, "_inventory_credential_scopes", lambda _o: ({11: ("global",)}, True))
    monkeypatch.setattr(sp, "_inventory_runtime_enrichment",
                        lambda _o, _p: {"cred_map": {11: cred}, "online": {11: 1},
                                        "runtime_ok": True})
    monkeypatch.setattr(sp, "_inventory_apply_devbox_engine_fallback",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(sp, "_inventory_apply_display_names", lambda *_a, **_k: None)
    monkeypatch.setattr(sp, "_inventory_apply_executor_fields",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(sp, "_inventory_apply_status_fields", lambda *_a, **_k: None)
    monkeypatch.setattr(sp, "_inventory_apply_capability_fields", lambda *_a, **_k: None)

    resp = sp.admin_list_sandbox_inventory(admin={"id": 1, "username": "admin"})

    assert resp["providers"] == []
    assert [w["credential_id"] for w in resp["workers"]] == [11]
    assert resp["workers"][0]["unbound"] is True
    assert resp["workers"][0]["device_name"] == "grape-111"
