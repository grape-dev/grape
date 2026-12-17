"""Issue #6833：可观测性总览的 degraded 语义与前端消费字段对齐。

钉死三件容易回归的事：

1. **读不到的段下发 null，不下发 0**：任务/用量/设备三段各自的查询失败必须点名进
   `degraded`，其聚合值（KPI 标量与图表段）为 null —— 空数组和全 0 桶在前端与
   「平台真的没有任务/设备」不可区分，用户看到的是 0 而不是「没拿到」。
2. **空范围不是降级**：可见仓库为空是正常的空结果，照旧下行 0/[]，不能标 degraded，
   否则用户的空页面永远挂着「部分数据不可用」。
3. **失败响应契约不变**：服务层整体失败仍由路由转 500 `{code, message}`，前端错误
   边界据此接管整页，而不是把异常摊成半张 0 值页面。
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest  # noqa: E402

from src.domains.insight.observability import overview as ov  # noqa: E402

VUE = (Path(__file__).resolve().parents[2] / "src" / "api" / "frontend" / "app"
       / "src" / "views" / "ObservabilityView.vue")

CHART_SECTIONS = ("task_outcome", "token_trend", "model_share")


def _grant_repo(uid, repo_key="gitcode:org/issue6833"):
    from src.kernel.session_manager import db, db_lock
    owner, _, name = repo_key.split(":", 1)[1].partition("/")
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin, is_join)"
                  " VALUES (?,?,?,?,1,1)", (uid, repo_key, owner, name))
        db.commit()


def _user(uid=6833):
    return {"id": uid, "username": "u6833", "org_id": 0}


@pytest.fixture(autouse=True)
def _clean_grant():
    """本文件只往 user_repos 里写一条临时授权，跑完清掉，不污染其它用例。"""
    yield
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=?", (6833,))
        db.commit()


def _boom(*_a, **_kw):
    raise RuntimeError("simulated source failure")


def test_failed_sections_are_named_and_nulled(monkeypatch):
    """三段数据源各失败一次 → 全部点名进 degraded，聚合值全为 null。"""
    from src.domains.runtime import public as rt_public
    from src.kernel import owner_db

    _grant_repo(6833)
    monkeypatch.setattr(rt_public, "obs_overview_task_rows_any", _boom, raising=False)
    monkeypatch.setattr(rt_public, "obs_overview_credential_status_rows_any", _boom, raising=False)
    # 只让 insight 库不可读：可见仓库解析也走 db_pair，一并打断会让 repo_keys 变空，
    # 那时三段都提前返回、根本不触发降级（测的就不是这条路径了）。
    _real_db_pair = owner_db.db_pair

    def _boom_insight(name, *a, **kw):
        if name == "insight":
            raise RuntimeError("simulated insight db failure")
        return _real_db_pair(name, *a, **kw)

    monkeypatch.setattr(owner_db, "db_pair", _boom_insight, raising=False)
    # rollup 一并不可用：直查失败且没有第二数据源，趋势段才该是 null
    import src.domains.insight.observability.metric_rollup as mr
    monkeypatch.setattr(mr, "overview_trends", lambda *_a, **_kw: None)

    got = ov.build_overview(_user(), range_str="24h")

    assert sorted(got["degraded"]) == ["engines", "tasks", "tokens"], got["degraded"]
    k = got["kpis"]
    assert k["queue_depth"] is None and k["success_rate"] is None, k
    assert k["p95_duration_s"] is None, k
    assert k["tokens"] is None, k
    assert k["engines_online"] is None and k["engines_total"] is None, k
    for name in CHART_SECTIONS:
        assert got["charts"][name] is None, (name, got["charts"])


def test_empty_scope_is_a_result_not_a_degradation(monkeypatch):
    """可见仓库为空：0/[] 是真实结果，不能标 degraded。"""
    import src.domains.insight.observability.metric_rollup as mr
    monkeypatch.setattr(mr, "overview_trends", lambda *_a, **_kw: None)

    got = ov.build_overview({"id": 683300, "username": "nobody", "org_id": 0}, range_str="24h")

    assert got["degraded"] == [], got["degraded"]
    assert got["scope"]["repos"] == 0
    assert got["kpis"]["queue_depth"] == 0
    assert got["kpis"]["tokens"] == 0
    assert got["charts"]["model_share"] == []


def test_route_failure_keeps_500_contract(monkeypatch):
    """服务层整体失败 → 路由 500 且 detail 契约不变（前端错误边界据此接管整页）。"""
    from fastapi.testclient import TestClient

    from src.api.deps import require_org_member
    from src.api.main import app
    import src.domains.insight.routes.observability as obs_routes

    user = dict(_user(6833), org_role="owner")
    app.dependency_overrides[require_org_member] = lambda: user
    monkeypatch.setattr(obs_routes, "build_overview", _boom)
    try:
        with TestClient(app) as cli:
            r = cli.get("/api/obs/overview", params={"range": "24h"})
            assert r.status_code == 500, r.text
            assert r.json()["detail"]["code"] == 500
    finally:
        app.dependency_overrides.pop(require_org_member, None)


def test_frontend_consumes_exactly_the_overview_fields(monkeypatch):
    """前端消费的总览字段 ⊆ 接口下发字段，且接口字段在视图里都有消费点。

    两个方向都要：后端改字段名而前端没跟（视图里不再出现该字段）= 卡片恒空；
    前端读一个后端不存在的字段 = 恒 `—`。
    """
    import src.domains.insight.observability.metric_rollup as mr
    monkeypatch.setattr(mr, "overview_trends", lambda *_a, **_kw: None)

    body = ov.build_overview({"id": 683300, "username": "nobody", "org_id": 0}, range_str="24h")
    src = VUE.read_text(encoding="utf-8")

    dropped = [k for k in body["kpis"] if not re.search(rf"\b{k}\b", src)]
    assert not dropped, f"接口下发但视图无消费点的 KPI 字段：{dropped}"
    assert not [c for c in CHART_SECTIONS if c not in src], "视图缺少图表段的消费点"
    assert "degraded" in src and "scope" in src

    block = src.split("// ═══ 总览 KPI 格式化 ═══")[1].split("// ═══ 生命周期 ═══")[0]
    consumed = set(re.findall(r"ovKpis(?:\.value)?\.([a-z_0-9]+)", src))
    consumed |= set(re.findall(r"\bk\.([a-z_0-9]+)", block))
    consumed.discard("value")          # `ovKpis.value = ...` 是赋值，不是读字段
    assert consumed, "视图里没有再读 ovKpis.*（契约断链）"
    assert consumed <= set(body["kpis"]), f"视图读取了接口不下发的字段：{consumed - set(body['kpis'])}"


def test_ops_overview_nulls_task_counts_when_degraded(monkeypatch):
    """`/api/dashboard/ops/overview` 的任务段失败时计数为 null，不是 0。

    卡片把 null 画成 `—`、把 0 画成 0：查询失败下发 0 等于告诉用户「平台上没有任务」。
    """
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "dashboard_task_status_counts", _boom, raising=False)

    resp = dashboard.get_ops_overview(repo="", user={"id": 1, "username": "admin", "org_id": 0,
                                                     "role": "admin"})

    assert "tasks" in resp["degraded"], resp["degraded"]
    assert resp["tasks"]["status_counts"] is None, resp["tasks"]
    assert resp["tasks"]["issue_stats"] is None, resp["tasks"]
    assert resp["tasks"]["stuck_count"] is None, resp["tasks"]
    # 列表字段保持 []，前端据此画空态而不是报错
    assert resp["tasks"]["stuck_tasks"] == []