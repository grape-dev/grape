from __future__ import annotations

from pathlib import Path


def _grape_server_src() -> str:
    root = Path(__file__).resolve().parents[2]
    return (root / "src" / "api" / "grape_server.py").read_text(encoding="utf-8")


def test_router_is_included_on_mgmt_entry():
    src = _grape_server_src()
    assert "llm_broker_admin" in src, "mgmt 入口没有挂载 LLM broker 形态管理路由 → 四进程下整块 404"
    i_admin = src.index("app.include_router(admin_router)")
    i_broker = src.index("_llm_broker_admin.router")
    assert i_broker > i_admin


def test_router_paths_match_frontend_calls():
    from src.domains.mgmt.routes import llm_broker_admin as api

    assert api.router.prefix == "/api/admin/llm-broker"
    paths = {getattr(r, "path", "") for r in api.router.routes}
    assert "" in paths or "/api/admin/llm-broker" in paths, "GET/PUT 根路径缺失"
    assert any(p.endswith("/probe") for p in paths), "探测端点缺失"


def test_frontend_calls_match_backend_paths():
    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "api('/llm-broker')" in vue
    assert "api('/llm-broker/probe'" in vue
    assert "prefix=\"/api/admin/llm-broker\"" in (
        root / "src/domains/mgmt/routes/llm_broker_admin.py"
    ).read_text(encoding="utf-8")


def test_panel_does_not_invent_deployment_values():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "38083" not in vue, "面板不应硬编码端口"
    assert "dpControl" not in vue, "控制面地址已下线，不得复活"
    assert "dpLiveControl" not in vue


def test_dataplane_block_carries_no_nginx_value():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    adm = (root / "src/domains/mgmt/routes/llm_broker_admin.py").read_text(encoding="utf-8")
    assert "dp_path" not in vue, "数据面块不得列对外路径（那是 nginx 配置）"
    assert '"path": "/llm-gw/"' not in adm, "后端也不应把路径当数据面部署参数下发"


def test_status_card_shows_full_entry_with_prefix():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "savedFullEntry" in vue, "状态卡未用拼好的完整入口"
    assert "broker.broker_url || '—'" not in vue.replace("kv_url", ""), \
        "入口行仍在直显裸 origin"
    assert "'/llm-gw'" in vue, "回落默认前缀的拼接缺失"
    assert "entry_embedded" in vue and "entry_off" in vue, "入口行缺 embedded/off 分态"


def test_probe_result_cleared_on_mode_switch_and_reload():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "watch(() => brokerForm.mode" in vue, "切形态未清探测结果"
    assert "brokerProbe.value = null" in vue, "loadBroker 未清探测结果"


def _lazy_paths(app):
    out = []
    for r in app.routes:
        ec = getattr(r, "effective_candidates", None)
        if ec is None:
            p = getattr(r, "path", "")
            if p:
                out.append(p)
            continue
        if callable(ec):
            ec = ec()
        out.extend(getattr(e, "path", "") for e in (ec or []))
    return out


def test_legacy_single_process_mounts_dataplane_routes():
    from src.api.main import app

    paths = _lazy_paths(app)
    assert "/api/llm-proxy/t1/{task_id}/{path:path}" in paths, \
        "main.app 缺 llm_proxy 数据面路由——单进程 embedded 形态会 404"
    assert "/api/runtime/llm-broker/resolve-token" in paths and \
        "/api/runtime/llm-broker/usage" in paths, \
        "main.app 缺 broker 控制面路由（external 数据面 /resolve-token 换票面）"


def test_mgmt_entry_does_not_mount_runtime_llm_proxy_dataplane():
    from src.api.grape_server import app

    paths = _lazy_paths(app)
    assert "/api/llm-proxy/t1/{task_id}/{path:path}" not in paths, \
        "mgmt 入口不得挂载 runtime 数据面路由（跨域直读 runtime 表，A11）"


def test_mgmt_entry_llm_proxy_rejects_missing_ticket():
    from fastapi.testclient import TestClient

    from src.api.grape_server import app

    client = TestClient(app)
    resp = client.post("/api/llm-proxy/t1/task-1/v1/chat/completions", json={})
    assert resp.status_code in (404, 405), resp.text

def test_broker_gate_reads_node_readiness_ready():
    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    import re
    assert "node_readiness" in vue
    assert not re.search(r"broker\.nodes_ready\b(?!_)", vue)
    assert "nodesReady" in vue
