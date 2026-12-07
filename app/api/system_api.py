"""端口状态 / 设置读写 / HTTPS 证书管理(P1-03) / 协议概览。"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Request

from app.api import ok
from app.core.certs import ensure_self_signed_cert
from app.core.models import PROTOCOLS

router = APIRouter(tags=["system"])

PORT_KEYS: dict[str, tuple[str, ...]] = {
    "http": ("http", "https"),
    "ws": ("ws",),
    "tcp": ("tcp",),
    "soap": ("soap",),
    "dubbo": ("dubbo",),
    "sql": ("sql",),
}


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    """返回管理端与各协议引擎运行状态和端口。"""
    config = request.app.state.config
    engines: dict[str, Any] = request.app.state.engines
    protocols: dict[str, Any] = {}
    for protocol in PROTOCOLS:
        engine = engines.get(protocol)
        ports = [config.port(key) for key in PORT_KEYS.get(protocol, (protocol,))]
        protocols[protocol] = {
            "running": bool(getattr(engine, "running", False)) if engine else False,
            "ports": ports,
            "enabled": engine is not None,
        }
    admin = engines.get("admin")
    return ok(
        {
            "protocols": protocols,
            "admin": {
                "running": bool(getattr(admin, "running", False)) if admin else True,
                "port": config.port("admin"),
            },
            "started_at": request.app.state.started_at,
            "version": request.app.state.store.version(),
        }
    )


@router.get("/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    """读取设置项（端口、日志策略、证书等 KV）。"""
    store = request.app.state.store
    config = request.app.state.config
    saved = await store.all_settings()
    return ok({"defaults": config.as_dict(), "saved": saved})


@router.put("/settings")
async def put_settings(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """写入设置项。注意：端口修改需重启进程后生效。"""
    store = request.app.state.store
    for key, value in dict(body.get("settings", body)).items():
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        await store.set_setting(str(key), str(value))
    return ok(None, "设置已保存（端口变更需重启生效）")


@router.post("/certs")
async def generate_cert(request: Request, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """生成或复用 HTTPS 自签证书。"""
    config = request.app.state.config
    cert, key = ensure_self_signed_cert(
        config.resolve_path(str(config.ssl.get("cert", "certs/server.crt"))),
        config.resolve_path(str(config.ssl.get("key", "certs/server.key"))),
        force=bool(body.get("force", False)),
    )
    return ok({"cert": str(cert), "key": str(key)}, "证书已就绪")
