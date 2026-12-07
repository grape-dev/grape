"""Provider 读路径必须按部署形态自适应域，不能把落库位置写死。

背景：三库拓扑下 `grape_t_sandbox_provider_config` / `grape_t_cloud_sandboxes`
的归属在仓库清单里记 runtime、在 beta 实况里在 mgmt。读路径一律走
`_fetch_across_domains`：只在 1146 / 表不存在时切域，其它异常原样抛（不得
静默降级成空计数，否则流控被绕过）。
"""
import types

import pytest

import src.kernel.bulk_read as br
from src.domains.runtime.routes import runtime as rt


class _TableMissing(Exception):
    def __str__(self):
        return "(1146, \"Table 'grape_prod_runtime.grape_t_cloud_sandboxes' doesn't exist\")"


class _Cursor:
    def __init__(self, rows, sink):
        self._rows = rows
        self._sink = sink

    def execute(self, sql, params=()):
        self._sink.append(sql)

    def fetchall(self):
        return self._rows


class _Ctx:
    def __init__(self, rows, sink):
        self._rows = rows
        self._sink = sink

    def __enter__(self):
        return _Cursor(self._rows, self._sink)

    def __exit__(self, *a):
        return False


def test_switches_domain_only_on_missing_table(monkeypatch):
    seen = []

    def fake_reader(domain=""):
        seen.append(domain)
        if domain == "runtime":
            raise _TableMissing()
        return _Ctx([("hit",)], seen)

    monkeypatch.setattr(br, "reader", fake_reader)
    rows = rt._fetch_across_domains("SELECT 1", (), ("runtime", "mgmt"))
    assert rows == [("hit",)]
    # 先试 runtime（清单口径），1146 后切 mgmt 并在该域真正执行查询
    assert seen[:2] == ["runtime", "mgmt"]
    assert "SELECT 1" in seen


def test_other_errors_are_not_swallowed(monkeypatch):
    def fake_reader(domain=""):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(br, "reader", fake_reader)
    with pytest.raises(RuntimeError):
        rt._fetch_across_domains("SELECT 1", (), ("runtime", "mgmt"))


def test_active_sandboxes_403_when_provider_not_owned(monkeypatch):
    import src.domains.mgmt.public as mgmt_public

    monkeypatch.setattr(mgmt_public, "sandbox_provider_owned_by", lambda *a, **k: False)
    monkeypatch.setattr(rt, "_fetch_across_domains", lambda *a, **k: [])
    with pytest.raises(Exception) as exc:
        rt.runtime_provider_active_sandboxes("prov-1", cred=types.SimpleNamespace(id=7))
    assert getattr(exc.value, "status_code", None) == 403


def test_active_sandboxes_provider_owner_via_mgmt_public(monkeypatch):
    """provider 属表归 mgmt：归属与上限只经 mgmt public，本文件不直查该表、不跨域试域。"""
    import src.domains.mgmt.public as mgmt_public

    seen_owner = []

    monkeypatch.setattr(mgmt_public, "sandbox_provider_owned_by",
                        lambda pid, cid: seen_owner.append((pid, cid)) or True)
    # Issue #4814：max/enabled 经 sandbox_provider_capacity_config 单点取。
    monkeypatch.setattr(mgmt_public, "sandbox_provider_capacity_config",
                        lambda pid: {"max": 25, "enabled": True, "configured": True})
    # [Issue #4453 S-C6] 流控与吊销门禁同判据：端点只经 runtime public 计数，
    # 不再在本文件复制 `state IN ('creating','running')` 的 SQL。
    import src.domains.runtime.public as rt_public
    monkeypatch.setattr(rt_public, "cloud_sandboxes_active_count", lambda pids: 3)
    monkeypatch.setattr(rt_public, "cloud_sandboxes_capacity_count",
                        lambda pids, exclude_task_ids=(): 3)
    out = rt.runtime_provider_active_sandboxes("prov-1", cred=types.SimpleNamespace(id=7))
    # Issue #4814 后响应在两基础字段之上增补容量闸口径（at_capacity 等），
    # 本用例只锁「归属经 mgmt public + 两基础字段」的原始意图。
    assert out["active_count"] == 3 and out["max_sandboxes"] == 25
    assert out["at_capacity"] is False
    assert seen_owner == [("prov-1", 7)]


def test_active_sandboxes_uses_same_predicate_as_revoke_gate(monkeypatch):
    """S-C6：流控计数必须与吊销门禁同源（同一 runtime public 函数），不得自复制 SQL。

    Issue #4814 起同源判据从「只数台账」升级为 ``cloud_sandboxes_capacity_count``
    （台账活性三态 + 在途认领占位）——流控端仍只经 runtime public，不自建 SQL。
    """
    import inspect

    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.public as rt_public

    monkeypatch.setattr(mgmt_public, "sandbox_provider_owned_by", lambda *a, **k: True)
    monkeypatch.setattr(mgmt_public, "sandbox_provider_capacity_config",
                        lambda pid: {"max": 25, "enabled": True, "configured": True})
    seen = []
    monkeypatch.setattr(rt_public, "cloud_sandboxes_active_count",
                        lambda pids: seen.append(list(pids)) or 3)
    monkeypatch.setattr(rt_public, "cloud_sandboxes_capacity_count",
                        lambda pids, exclude_task_ids=(): seen.append(list(pids)) or 3)
    out = rt.runtime_provider_active_sandboxes("prov-1", cred=types.SimpleNamespace(id=7))
    assert out["active_count"] == 3 and out["max_sandboxes"] == 25
    assert seen == [["prov-1"]], "流控必须把 provider 列表交给同一判据函数"
    # 只看代码行（注释里会提到表名/旧 SQL 供后来者理解，不算复制判据）
    _code = "\n".join(ln.split("#", 1)[0] for ln in
                      inspect.getsource(rt.runtime_provider_active_sandboxes).splitlines())
    assert "grape_t_cloud_sandboxes" not in _code, "流控端不得再直查沙箱表/复制活性 SQL"
    assert "COUNT(*)" not in _code


def test_active_sandboxes_max_defaults_when_row_missing(monkeypatch):
    """Issue #4814 起缺行不再回落 ``or 10``：max=0 + configured/enabled=False，
    认领准入与流控两侧同口径 fail-open（不把「没配置」画成「恒满」或「默认 10」）。"""
    import src.domains.mgmt.public as mgmt_public

    monkeypatch.setattr(mgmt_public, "sandbox_provider_owned_by", lambda *a, **k: True)
    monkeypatch.setattr(mgmt_public, "sandbox_provider_capacity_config",
                        lambda pid: {"max": 0, "enabled": False, "configured": False})
    import src.domains.runtime.public as rt_public
    monkeypatch.setattr(rt_public, "cloud_sandboxes_active_count", lambda pids: 0)
    monkeypatch.setattr(rt_public, "cloud_sandboxes_capacity_count",
                        lambda pids, exclude_task_ids=(): 0)
    out = rt.runtime_provider_active_sandboxes("prov-1", cred=types.SimpleNamespace(id=7))
    assert out["active_count"] == 0 and out["max_sandboxes"] == 0
    assert out["configured"] is False and out["enabled"] is False
    assert out["at_capacity"] is False
