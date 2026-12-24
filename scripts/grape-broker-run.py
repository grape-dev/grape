from __future__ import annotations

import os
import sys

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
        return {"ok": True}

    @app.get("/metrics")
    async def metrics():
        from fastapi import Response
        from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
        from src.domains.insight.observability import registry as _reg
        return Response(content=generate_latest(_reg), media_type=CONTENT_TYPE_LATEST)

    return app


def _secret_config_error() -> str:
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
    os.environ.setdefault("GRAPE_LLM_BROKER_DATAPLANE", "1")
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

    port = int(os.environ.get("GRAPE_LLM_BROKER_PORT", "8095"))
    uvicorn.run(_app, host=os.environ.get("GRAPE_LLM_BROKER_HOST", "127.0.0.1"),
                port=port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
