"""Authz Server（第 5 进程 :38085）——只做 PDP：判定 + 授权配置 + 审计。

边界（与 permission-model-v2.md 对齐）：
- 不知道业务路由、不 JOIN 业务表；
- 独立库 `grape_auth`、独立发版；
- 判定不可用 → 503 fail-closed（不是 403，也不放行）。
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api.version_check import ensure_python_version

ensure_python_version()

from src.api.contract_versioning import CONTRACT_VERSION
from src.domains.authz import db, service
from src.domains.authz.routes import router


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    # 首启最小种子（能力目录 + 系统包）；生产以 registry/sync 覆盖
    service.seed_min()
    yield
    db.reset()


app = FastAPI(
    title="Grape Authz Server",
    version=CONTRACT_VERSION,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

app.include_router(router)