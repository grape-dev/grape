from __future__ import annotations

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


async def _report_presence_once() -> str:
    ctrl = (os.environ.get("GRAPE_LLM_BROKER_CONTROL_URL") or "").strip().rstrip("/")
    if not ctrl:
        return "skipped"
    from src.domains.runtime.routes.llm_proxy import _node_auth_headers
    headers = _node_auth_headers()
    if "X-Broker-Node-Id" not in headers:
        return "skipped"
    url = ctrl + "/api/runtime/llm-broker/node/presence"
    import asyncio as _aio
    _CTRL_TIMEOUT_S = 2.0

    async def _post():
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
                _backoff = 2 ** (attempt - 1)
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
        return {"ok": True, "name": "llm-proxy"}

    @app.get("/metrics")
    async def metrics():
        from fastapi import Response
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
        from src.domains.insight.observability import registry as _reg
        return Response(content=generate_latest(_reg), media_type=CONTENT_TYPE_LATEST)

    return app


def _node_credential_config_error() -> str:
    node_id = (os.environ.get("GRAPE_BROKER_NODE_ID") or "").strip()
    secret = (os.environ.get("GRAPE_BROKER_NODE_SECRET") or "").strip()
    if node_id and secret:
        return ""
    return ("set GRAPE_BROKER_NODE_ID and GRAPE_BROKER_NODE_SECRET in the proxy env "
            "(create a node credential in the admin console; spec §C2)")


def _transport_config_error() -> str:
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
    os.environ["GRAPE_LLM_BROKER_DATAPLANE"] = "1"
    os.environ["GRAPE_LLM_BROKER_MODE"] = "external"
    _db_env = [k for k in os.environ
               if k.startswith(("DEVOPS_DB_", "GRAPE_DB_")) or k in ("DATABASE_URL",)]
    if _db_env:
        print(f"WARN: broker dataplane process sees DB env vars {sorted(_db_env)} — "
              f"it is supposed to run DB-free (ignore if this is a local test shell)",
              file=sys.stderr)
    _app = build_app()
    try:
        from src.domains.insight.observability.tracing import (
            instrument_fastapi_app,
            setup_tracing,
        )
        setup_tracing("llm-broker-dataplane")
        instrument_fastapi_app(_app)
    except Exception as _te:
        print(f"WARN: llm-broker tracing setup skipped: {_te}", file=sys.stderr)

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
            )
        except Exception as _pe:
            print(f"WARN: llm-broker pyroscope agent setup failed: {_pe}",
                  file=sys.stderr)
    else:
        print("INFO: pyroscope agent off (GRAPE_PYROSCOPE_ENDPOINT unset) — "
              "A13 profile leg awaits the observability stack", file=sys.stderr)

    import uvicorn

    port = int(os.environ.get("GRAPE_LLM_BROKER_PORT", "8085"))
    uvicorn.run(_app, host=os.environ.get("GRAPE_LLM_BROKER_HOST", "127.0.0.1"),
                port=port, log_level="info", proxy_headers=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
