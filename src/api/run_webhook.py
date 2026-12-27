import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import FastAPI
from src.domains.runtime.routes.webhook import router as webhook_router
from src.api.db_setup import init_database
from src.kernel.config import _load_accounts
from src.api.exception_handlers import INTERNAL_ERROR_MESSAGE, log_api_error
from src.api.contract_versioning import CONTRACT_VERSION

app = FastAPI(title="Agentic DevOps Webhook", version=CONTRACT_VERSION)
app.include_router(webhook_router)

try:
    from src.kernel.otel import instrument_fastapi
    instrument_fastapi(app, "grape-webhook")
except Exception:
    pass

init_database()
_load_accounts()


@app.get("/health")
async def health():
    return {"status": "ok", "version": CONTRACT_VERSION, "service": "webhook"}


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    rid = log_api_error(request, exc)
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=500, headers={"X-Request-ID": rid},
                         content={"code": 500, "message": INTERNAL_ERROR_MESSAGE})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("src.api.run_webhook:app", host="0.0.0.0", port=8080, proxy_headers=False)
