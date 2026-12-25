"""管理路由必须在四进程的 mgmt 入口真的挂上（阶段 1 P4）。

为什么单开一条：本仓四进程拆分后，「只在单体 main.py 挂载」导致整块 404 已经
发生过两次（IM 渠道 / engines/meta，见 grape_server.py 里的两处注释）。前端刚
补的表单若 404，表现是「点了没反应」，比后端 500 更难查。

判据分两层：
1. 源级：grape_server.py 在 admin_router 之后 include 了本 router（静态、零副作用）；
2. 对象级：router 前缀与三条路径符合前端实际调用的 /api/admin/llm-broker*。

⚠️ 不要用 TestClient 起整个 mgmt app 来做这条断言——import 会触发帮助页生成器
覆写 `src/api/frontend/shell/openapi.json`（与本次改动无关的既有副作用），
测试跑完把工作树弄脏。运行期的真实证据用 401/403 探针单独做（见交付记录）。
"""
from __future__ import annotations

from pathlib import Path


def _grape_server_src() -> str:
    root = Path(__file__).resolve().parents[2]
    return (root / "src" / "api" / "grape_server.py").read_text(encoding="utf-8")


def test_router_is_included_on_mgmt_entry():
    src = _grape_server_src()
    assert "llm_broker_admin" in src, "mgmt 入口没有挂载 LLM broker 形态管理路由 → 四进程下整块 404"
    # 顺序：必须在 admin_router 挂载之后（同前缀族，且注释说明理由）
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
    """前端写的 URL 与后端前缀必须同源，否则只会在浏览器里 404。"""
    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "api('/llm-broker')" in vue
    assert "api('/llm-broker/probe'" in vue
    # api() 对非 /api/ 开头的路径拼 /api/admin → 最终 /api/admin/llm-broker[/probe]
    assert "prefix=\"/api/admin/llm-broker\"" in (
        root / "src/domains/mgmt/routes/llm_broker_admin.py"
    ).read_text(encoding="utf-8")


def test_panel_does_not_invent_deployment_values():
    """面板不得硬编码部署层数值。

    真机教训：控制面地址被写死 127.0.0.1:38083（本仓模板里的 worker 端口），
    而 8090 实例实际是 8093——页面看起来"权威"，实际在撒谎。部署层数值不上面板——数据面绑定看部署 env/nginx conf（2026-12-15 裁定）。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "38083" not in vue, "面板不应硬编码端口"
    # 2026-12-15 裁定：「数据面进程」小节整体下线，监听地址并入生效状态卡；
    # 控制面地址（broker 内网读取地址）不再上面板——它是数据面 env 的事实，
    # 排障看 /_internal/info 或部署 env，面板列它只制造第二份易漂移的展示值。
    assert "dpControl" not in vue, "控制面地址已下线，不得复活"
    assert "dpLiveControl" not in vue


def test_dataplane_block_carries_no_nginx_value():
    """数据面块只放进程自己的值。

    对外路径（/llm-gw/）是 nginx 的 location，进程根本不知道它；把它列在
    「数据面进程」下面，读者会以为改 env 能改路径。入口 URL 里已经带着这段。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    adm = (root / "src/domains/mgmt/routes/llm_broker_admin.py").read_text(encoding="utf-8")
    assert "dp_path" not in vue, "数据面块不得列对外路径（那是 nginx 配置）"
    assert '"path": "/llm-gw/"' not in adm, "后端也不应把路径当数据面部署参数下发"


def test_status_card_shows_full_entry_with_prefix():
    """生效状态卡的入口 URL 是完整入口（已保存 origin + 已保存前缀）。

    origin 化后 broker_url 只存 origin——状态卡直接回显它会让读者以为入口
    不带前缀，而实际签出的票面入口都带；显示值必须与签票口径一致。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "savedFullEntry" in vue, "状态卡未用拼好的完整入口"
    assert "broker.broker_url || '—'" not in vue.replace("kv_url", ""), \
        "入口行仍在直显裸 origin"
    assert "'/llm-gw'" in vue, "回落默认前缀的拼接缺失"
    # 三态：embedded 显示「每任务派生」示意（入口=任务 server_url+原生路由，
    # 非全局值）；off 显示不转发——切到这两档时入口行不再空白让人误以为没入口
    assert "entry_embedded" in vue and "entry_off" in vue, "入口行缺 embedded/off 分态"


def test_probe_result_cleared_on_mode_switch_and_reload():
    """探测结果只属于点击那一刻的视图：切形态/刷新时清掉，不留过期红绿。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    assert "watch(() => brokerForm.mode" in vue, "切形态未清探测结果"
    assert "brokerProbe.value = null" in vue, "loadBroker 未清探测结果"


def test_legacy_single_process_mounts_dataplane_routes():
    """钉面：legacy 单进程（src/api/main.py）必须同样挂
    llm_proxy.router 与 control_router——签票链在 main 进程（runtime.router
    的 /env），embedded 票据 rebase 后指向 {server_url}/api/llm-proxy/t1/<task>，
    只挂 worker server（grape_worker_server.py）会让单进程 embedded 404。
    路由自带门控（bearer 票据 + wrong-door 判定），不配置即休眠。
    断言走懒挂载节点（_IncludedRouter.effective_candidates）：本仓 include_router
    延迟物化，import 期 app.routes 顶层只见节点不见 path。"""
    from src.api.main import app

    def _lazy_paths():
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

    paths = _lazy_paths()
    assert "/api/llm-proxy/t1/{task_id}/{path:path}" in paths, \
        "main.app 缺 llm_proxy 数据面路由——单进程 embedded 形态会 404"
    assert "/api/runtime/llm-broker/resolve-token" in paths and \
        "/api/runtime/llm-broker/usage" in paths, \
        "main.app 缺 broker 控制面路由（external 数据面 /resolve-token 换票面）"

def test_broker_gate_reads_node_readiness_ready():
    """external 就绪闸门读后端下发的 node_readiness.ready，不读未定义字段。"""
    root = Path(__file__).resolve().parents[2]
    vue = (root / "src/api/frontend/app/src/views/AdminView.vue").read_text(encoding="utf-8")
    import re
    assert "node_readiness" in vue
    assert not re.search(r"broker\.nodes_ready\b(?!_)", vue)
    assert "nodesReady" in vue
