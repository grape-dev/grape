"""LLM Broker 独立数据面进程入口（阶段 1 第五进程，2026-12-05）。

与 grape 主控同仓同代码：挂载与 embedded 形态完全相同的 `llm_proxy.router`
（契约见 docs/llm-broker-dataplane-contract-v1.md；契约回归同一套
tests/runtime/test_llm_broker_contract_blackbox.py——`GRAPE_BROKER_UNDER_TEST`
指向本进程入口即对真 HTTP 跑）。

凭据/吊销解析：按形态走同一 `llm_proxy.router` 数据源分支——external（默认）走
控制面拉取：数据面持一次性 ctrl 票（`issue_ctrl_ticket`）向
`GRAPE_LLM_BROKER_CONTROL_URL` 的 `/resolve` 拉取 task→上游+key（TTL 缓存，
吊销/凭据变更延迟有界），`/usage` 同通道批量上报；embedded 形态回落
`_resolve_task_llm` + 失效名单表查（本地库）。两种形态路由/契约零变化。

用法（对照 grape-aw11f-run.sh 的 env 面板；**本进程零 DB 凭据**）：
  # 签名密钥二选一，config 优先（与用户 JWT 轮换池同模式）：
  #   configs/security.json -> llm_broker.secret_keys + kid_current（推荐，支持轮换）
  #   GRAPE_LLM_TOKEN_SECRET=...  （兼容回退，单密钥无 kid 轮换）
  # 独立进程不得回退 embedded keyring 派生——这里强制要求显式配置。
  GRAPE_LLM_BROKER_CONTROL_URL=http://127.0.0.1:8093   # 控制面（同机环回）
  python scripts/grape-broker-run.py            # 默认 127.0.0.1:8095（仅本机可连）
  GRAPE_LLM_BROKER_PORT=8096 python ...         # 自定端口
"""
from __future__ import annotations

import os
import sys

# 仓根入 sys.path（以脚本位置锚定，兼容任意 CWD/systemd 启动）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def build_app():
    from fastapi import FastAPI

    from src.domains.runtime.routes import llm_proxy

    app = FastAPI(title="grape llm-broker dataplane",
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(llm_proxy.router)

    @app.get("/healthz")
    async def healthz():
        # 对外可达（经 nginx /llm-gw/healthz，沙箱也能打）——只回存活事实。
        # 拓扑一律不出现在这里：那是内部信息，公开等于给攻击者递地图。
        return {"ok": True}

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


def _secret_config_error() -> str:
    """票据签名密钥配置检查：config 轮换池（推荐）或 env 兼容回退二选一。

    独立数据面进程不能回退 embedded keyring 派生（跨进程不可得），所以两者都空时
    必须拒绝启动；config 池存在时必须能解析且 kid_current 在池内。
    """
    from src.kernel.security_config import (
        get_llm_broker_kid_current, get_llm_broker_secret_keys, parse_secret_pool)
    pool_raw = get_llm_broker_secret_keys()
    if pool_raw:
        pool, err = parse_secret_pool(pool_raw, "llm_broker.secret_keys")
        if err:
            return err
        if get_llm_broker_kid_current() not in pool:
            return "llm_broker.kid_current 未配置或不在 llm_broker.secret_keys 中"
        return ""
    if (os.environ.get("GRAPE_LLM_TOKEN_SECRET") or "").strip():
        return ""
    return ("configure security.json llm_broker.secret_keys + kid_current, or set "
            "GRAPE_LLM_TOKEN_SECRET, for the external broker process "
            "(embedded keyring fallback is not available cross-process)")


def main() -> int:
    _secret_err = _secret_config_error()
    if _secret_err:
        print(f"FATAL: {_secret_err}", file=sys.stderr)
        return 2
    # 数据面角色位（阶段 1 P1）：本进程是数据面——控制面/签票链不得据此分叉，
    # 同时在多进程共 env 的部署里给出一条可判定的身份标记。
    os.environ.setdefault("GRAPE_LLM_BROKER_DATAPLANE", "1")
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

    port = int(os.environ.get("GRAPE_LLM_BROKER_PORT", "8095"))
    # 默认只听环回：这张进程手里有真实凭据，默认不该被其它机器直连。
    # 要对外必须显式设 GRAPE_LLM_BROKER_HOST（部署层用 nginx 反代，而不是直接监听公网）。
    uvicorn.run(_app, host=os.environ.get("GRAPE_LLM_BROKER_HOST", "127.0.0.1"),
                port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
