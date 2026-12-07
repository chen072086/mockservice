"""FastAPI 管理端应用组装 + 静态单页托管 + 统一响应包装。"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import RuleValidationError
from app.core.rule_store import RuleStore
from app.api import fail
from app.api.logs_api import router as logs_router
from app.api.rules_api import router as rules_router
from app.api.system_api import router as system_router
from app.api.yaml_api import router as yaml_router


def create_app(
    store: RuleStore,
    logger: RequestLogger,
    config: Config,
    engines: dict[str, Any] | None = None,
) -> FastAPI:
    """构造管理端 FastAPI 应用。"""
    app = FastAPI(
        title="Interface Mock Server Admin",
        description="多协议 Mock 服务端管理接口",
        version="1.0.0",
    )
    app.state.store = store
    app.state.logger = logger
    app.state.config = config
    app.state.engines = engines or {}
    app.state.started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @app.exception_handler(RuleValidationError)
    async def _rule_validation_handler(_: Request, exc: RuleValidationError) -> JSONResponse:
        return fail(4001, str(exc))

    @app.exception_handler(RequestValidationError)
    async def _request_validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            f"{'.'.join(str(x) for x in item.get('loc', []))}: {item.get('msg', '')}"
            for item in exc.errors()
        ]
        return fail(4002, "请求参数错误：" + "; ".join(errors))

    @app.exception_handler(Exception)
    async def _generic_handler(_: Request, exc: Exception) -> JSONResponse:
        return fail(5000, f"服务端错误: {exc}", status_code=500)

    app.include_router(rules_router, prefix="/api/rules")
    app.include_router(logs_router, prefix="/api/logs")
    app.include_router(yaml_router, prefix="/api/yaml")
    app.include_router(system_router, prefix="/api/system")

    @app.get("/api/health", include_in_schema=False)
    async def health() -> dict[str, Any]:
        from app.api import ok

        return ok({"status": "up", "started_at": app.state.started_at})

    web_dir = Path(__file__).resolve().parents[1] / "web"
    if web_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")
    return app
