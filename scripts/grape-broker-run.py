"""LLM Broker 独立数据面进程入口（阶段 1 第五进程，2026-12-05）。

与 grape 主控同仓同代码：挂载与 embedded 形态完全相同的 `llm_proxy.router`
（契约见 docs/design/llm-broker-random-token-spec.md；契约回归同一套
tests/runtime/test_llm_broker_contract_blackbox.py——`GRAPE_BROKER_UNDER_TEST`
指向本进程入口即对真 HTTP 跑）。

凭据/吊销解析：按形态走同一 `llm_proxy.router` 数据源分支——external（默认）走
控制面拉取：数据面带节点凭据（spec §C2：`X-Broker-Node-Id` + Bearer node secret
+ 指纹）向 `GRAPE_LLM_BROKER_CONTROL_URL` 的 `/resolve-token` 一次往返验票换
key（TTL 缓存，吊销/凭据变更延迟有界），`/usage` 同通道批量上报（ctr1 票已
退役，数据面不再自签内部票）；embedded 形态回落 `_resolve_task_llm` + 失效
名单表查（本地库）。两种形态路由/契约零变化。

用法（对照 grape-aw11f-run.sh 的 env 面板；**本进程零 DB 凭据**）：
  # 节点凭据（管理台「新建节点」show-once；库只存 sha256）——缺任一拒起：
  GRAPE_BROKER_NODE_ID=broker-sh-1
  GRAPE_BROKER_NODE_SECRET=<32B show-once>
  # 指纹由进程自动按 /etc/machine-id 计算；不要写进 env（与 secret 同处泄露=第二因子一起丢）
  GRAPE_LLM_BROKER_CONTROL_URL=http://127.0.0.1:38083  # 控制面（同机环回，基线 worker 端口）
  python scripts/grape-broker-run.py            # 默认 127.0.0.1:8085（仅本机可连）
  GRAPE_LLM_BROKER_PORT=8096 python ...         # 自定端口
"""
from __future__ import annotations

import os
import sys

# 仓根入 sys.path（以脚本位置锚定，兼容任意 CWD/systemd 启动）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


async def _report_presence_once() -> str:
    """上报一次节点 presence 并返回状态分类（ok/denied/unauthorized/http/network/skipped）。

    网络类失败按退避重试（1s→2s→4s→8s，共 5 次尝试，最坏含 5×2s 超时约 25s）：与 worker 同批 systemd
    重启时控制面常晚几秒就绪（实测同批 restart 自报扑空 All connection
    attempts failed；实测同批 restart worker systemd started→Uvicorn 就绪约 7-8s）——单次打点会把「晚就绪」误记成节点离线半天。403 指纹
    不符/HTTP 拒绝不重试：那是管理员动作，重试也没用。
    """
    ctrl = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL") or "").strip().rstrip("/")
    if not ctrl:
        return "skipped"
    from src.domains.runtime.routes.llm_proxy import _node_auth_headers
    headers = _node_auth_headers()
    if "X-Broker-Node-Id" not in headers:
        return "skipped"
    url = ctrl + "/api/runtime/llm-broker/node/presence"
    import asyncio as _aio
    # 来源：实测（8090 真机）——环回控制面 presence 往返亚秒级；2s 覆盖 ~3 倍余量，
    # 超时即按网络类失败进入退避重试（最坏约 25s，罩住 worker 同批重启 ~8s 就绪）。
    _CTRL_TIMEOUT_S = 2.0

    async def _post():
        """返回 (resp, err)；err 非 None = 网络类失败（可退避重试）。"""
        try:
            import httpx
            async with httpx.AsyncClient(timeout=_CTRL_TIMEOUT_S) as c:
                r = await c.post(url, headers=headers, json={})
            return r, None
        except Exception as e:
            return None, e

    for attempt in range(1, 6):
        r, err = await _post()
        if err is not None:
            print(f"WARN: node presence self-report failed (attempt {attempt}/5): {err}",
                  file=sys.stderr)
            if attempt < 5:
                _backoff = 2 ** (attempt - 1)  # 1s → 2s → 4s → 8s
                print(f"INFO: node presence retry in {_backoff}s", file=sys.stderr)
                await _aio.sleep(_backoff)
            continue
        if r.status_code == 200:
            try:
                st = str((r.json() or {}).get("status") or "")
            except Exception:
                st = ""
            print(f"INFO: node presence reported status={st} "
                  f"node_id={headers.get('X-Broker-Node-Id', '')}", file=sys.stderr)
            return "denied" if st in ("pending_fingerprint", "") else "ok"
        elif r.status_code == 403:
            print("WARN: node presence rejected (fingerprint mismatch) — "
                  "confirm/adopt in admin console", file=sys.stderr)
            return "denied"
        elif r.status_code == 401:
            print("WARN: node presence rejected (credentials revoked/invalid)", file=sys.stderr)
            return "unauthorized"
        else:
            print(f"WARN: node presence HTTP {r.status_code}", file=sys.stderr)
            return "http"
    print("WARN: node presence self-report gave up after 5 attempts (control plane slow to start?)",
          file=sys.stderr)
    return "network"


async def _presence_heartbeat_loop() -> str:
    """周期心跳：上报 presence 并按控制面结果退役/恢复本进程凭据缓存。"""
    import asyncio as _aio
    from src.domains.runtime import llm_broker_nodes as _nodes
    from src.domains.runtime.routes import llm_proxy as _lp
    last = "network"
    while True:
        last = await _report_presence_once()
        if last in ("denied", "unauthorized"):
            _lp._retire_dataplane_node(f"presence rejected ({last})")
        elif last == "ok":
            _lp._reinstate_dataplane_node()
        await _aio.sleep(_nodes.HEARTBEAT_INTERVAL_S)


def build_app():
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from src.domains.runtime.routes import llm_proxy

    @asynccontextmanager
    async def _lifespan(_app):
        import asyncio as _aio
        # 持引用（CS7-07）：未引用的 create_task 异常无人回收；shutdown 时取消
        def _on_presence_done(t):
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                print(f"ERROR: presence task crashed: {exc}", file=sys.stderr)

        _presence_task = _aio.create_task(_presence_heartbeat_loop())
        _presence_task.add_done_callback(_on_presence_done)
        try:
            yield
        finally:
            _presence_task.cancel()
            try:
                await _presence_task
            except _aio.CancelledError:
                pass

    app = FastAPI(title="grape llm-broker dataplane",
                  docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_lifespan)
    app.include_router(llm_proxy.router)

    @app.get("/healthz")
    async def healthz():
        # 对外可达（经 nginx /llm-gw/healthz，沙箱也能打）——只回存活事实+
        # 服务名：探针只认 {"ok":true,"name":"llm-proxy"}，防止前缀误配到
        # 其它同样回 {"ok":true} 的服务（含主控自己的 healthz）造成假绿。
        # 拓扑一律不出现在这里：那是内部信息，公开等于给攻击者递地图。
        return {"ok": True, "name": "llm-proxy"}

    @app.get("/metrics")
    async def metrics():
        # Prometheus 指标（A13）：请求量/上游时延/活跃流/meter 丢弃。导出与
        # insight `start_metrics_server` 同一个 registry（broker_metrics 注册处）。
        # 本进程默认只听环回；对外网关按仓内姿势对 /llm-gw/metrics 显式 404
        # （nginx conf 与内部信息端点挡板同款）——metrics 面不经业务网关。
        from fastapi import Response
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
        from src.domains.insight.observability import registry as _reg
        return Response(content=generate_latest(_reg), media_type=CONTENT_TYPE_LATEST)

    return app


def _node_credential_config_error() -> str:
    """节点凭据配置检查（spec §C2）：数据面调用控制面必须带节点身份，缺则拒起。

    ctr1 票退役后控制面唯一鉴权=节点凭据（X-Broker-Node-Id + Bearer secret +
    指纹）；缺配在启动时 fail-fast，不静默跑成「每个请求都 401」。
    """
    node_id = (os.environ.get("GRAPE_BROKER_NODE_ID") or "").strip()
    secret = (os.environ.get("GRAPE_BROKER_NODE_SECRET") or "").strip()
    if node_id and secret:
        return ""
    return ("set GRAPE_BROKER_NODE_ID and GRAPE_BROKER_NODE_SECRET in the proxy env "
            "(create a node credential in the admin console; spec §C2)")


def _transport_config_error() -> str:
    """传输校验（random-token spec §C4）：非环回 http 的 CONTROL_URL 拒起。

    本进程对控制面出示节点凭据/换真 key——明文跨机传输凭据=信任链旁路。
    环回 http 保留（同机部署默认形态）；跨机必须 https。
    """
    ctrl = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL", "") or "").strip()
    if not ctrl:
        return ""
    from urllib.parse import urlparse
    p = urlparse(ctrl)
    loopback = p.hostname in ("127.0.0.1", "localhost", "::1")
    if p.scheme != "https" and not loopback:
        return (f"GRAPE_LLM_BROKER_CONTROL_URL must be https for non-loopback "
                f"hosts (got {ctrl}); plaintext credentials across machines "
                f"are a trust-chain bypass")
    return ""


def main() -> int:
    _transport_err = _transport_config_error()
    if _transport_err:
        print(f"FATAL: {_transport_err}", file=sys.stderr)
        return 2
    _node_err = _node_credential_config_error()
    if _node_err:
        print(f"FATAL: {_node_err}", file=sys.stderr)
        return 2
    # 本脚本只起 external 独立数据面：角色位与形态由脚本强制注入，
    # 部署 env 无需再写 GRAPE_LLM_BROKER_DATAPLANE / GRAPE_LLM_BROKER_MODE
    # （强制覆盖防误继承）：角色位=数据面，形态=external。
    os.environ["GRAPE_LLM_BROKER_DATAPLANE"] = "1"
    os.environ["GRAPE_LLM_BROKER_MODE"] = "external"
    # 免 DB 守卫（P1）：数据面不该持有任何 DB 凭据。这里不 exit（测试/过渡环境常
    # 继承父进程 env），但必须喊出来——部署验收同时断言 env 里没有这些键。
    _db_env = [k for k in os.environ
               if k.startswith(("DEVOPS_DB_", "GRAPE_DB_")) or k in ("DATABASE_URL",)]
    if _db_env:
        print(f"WARN: broker dataplane process sees DB env vars {sorted(_db_env)} — "
              f"it is supposed to run DB-free (ignore if this is a local test shell)",
              file=sys.stderr)
    _app = build_app()
    # tracing 接线（A13）：未设 GRAPE_OTLP_ENDPOINT 时零开销 no-op；设了且装了
    # instrumentation 包时自动产生 FastAPI 服务端 span。
    try:
        from src.domains.insight.observability.tracing import (
            instrument_fastapi_app,
            setup_tracing,
        )
        setup_tracing("llm-broker-dataplane")
        instrument_fastapi_app(_app)
    except Exception as _te:
        print(f"WARN: llm-broker tracing setup skipped: {_te}", file=sys.stderr)

    # profiling 接线（A13 第四项）：未设 GRAPE_PYROSCOPE_ENDPOINT 时零开销
    # （不导入 SDK、不附着采样线程）；设了则进程内 pyroscope agent 开始采样，
    # 火焰图按应用名 llm-broker-dataplane 聚合到 Pyroscope 服务端。
    _pyro = (os.environ.get("GRAPE_PYROSCOPE_ENDPOINT", "") or "").strip()
    if _pyro:
        try:
            import pyroscope
            pyroscope.configure(
                application_name=os.environ.get(
                    "GRAPE_PYROSCOPE_APP", "llm-broker-dataplane"),
                server_address=_pyro,
                sample_rate=int(
                    os.environ.get("GRAPE_PYROSCOPE_SAMPLE_RATE", "100") or 100),
                # sample_rate 100 <undecided: 需 profiling 开销与采样密度
                # 的实测权衡>——100（全采样）为占位默认，env 可覆盖。
            )
        except Exception as _pe:
            print(f"WARN: llm-broker pyroscope agent setup failed: {_pe}",
                  file=sys.stderr)
    else:
        print("INFO: pyroscope agent off (GRAPE_PYROSCOPE_ENDPOINT unset) — "
              "A13 profile leg awaits the observability stack", file=sys.stderr)

    import uvicorn

    port = int(os.environ.get("GRAPE_LLM_BROKER_PORT", "8085"))
    # 默认只听环回：这张进程手里有真实凭据，默认不该被其它机器直连。
    # 要对外必须显式设 GRAPE_LLM_BROKER_HOST（部署层用 nginx 反代，而不是直接监听公网）。
    uvicorn.run(_app, host=os.environ.get("GRAPE_LLM_BROKER_HOST", "127.0.0.1"),
                port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
