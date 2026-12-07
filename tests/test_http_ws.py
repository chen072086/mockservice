"""HTTP(S) 与 WebSocket 引擎的原生客户端验收测试。"""
from __future__ import annotations

import json

import httpx
import pytest
from websockets.asyncio.client import connect as ws_connect

from app.engines.http_engine import HttpEngine
from app.engines.ws_engine import WsEngine
from conftest import running_engine

HTTP_RULE = {
    "name": "HTTP 用户查询",
    "protocol": "http",
    "priority": 10,
    "enabled": True,
    "matchers": [
        {"type": "path", "params": {"pattern": "/api/user/{uid}"}},
        {"type": "method", "params": {"methods": ["GET"]}},
    ],
    "action": {
        "type": "response",
        "params": {
            "status_code": 200,
            "headers": {"Content-Type": "application/json"},
            "body_template": '{"uid":"{{ request.path_params.uid }}","ok":true}',
            "delay_ms": 0,
        },
    },
}


@pytest.mark.asyncio
async def test_http_hit_miss_hot_update_and_fault(env) -> None:
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    port = config.port("http")
    async with running_engine(engine, port):
        # 空规则启动时返回 404
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"http://127.0.0.1:{port}/api/user/1")
            assert response.status_code == 404

        # 运行中新建规则，下一次请求立即生效（热更新 ≤1s）
        await store.create_rule(HTTP_RULE)
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"http://127.0.0.1:{port}/api/user/42")
            assert response.status_code == 200
            assert response.json() == {"uid": "42", "ok": True}
            response = await client.post(f"http://127.0.0.1:{port}/api/user/42")
            assert response.status_code == 404

        await store.create_rule({
            "name": "5xx 注入",
            "protocol": "http",
            "priority": 5,
            "enabled": True,
            "matchers": [{"type": "path", "params": {"pattern": "/fault"}}],
            "action": {
                "type": "response",
                "params": {"status_code": 200, "body_template": "never", "fault": "5xx"},
            },
        })
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"http://127.0.0.1:{port}/fault")
            assert response.status_code == 503


@pytest.mark.asyncio
async def test_http_json_body_matcher_and_template(env) -> None:
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    port = config.port("http")
    await store.create_rule({
        "name": "下单",
        "protocol": "http",
        "priority": 10,
        "enabled": True,
        "matchers": [
            {"type": "path", "params": {"pattern": "/api/order"}},
            {"type": "method", "params": {"methods": ["POST"]}},
            {"type": "body_json", "params": {"path": "$.amount", "op": "gt", "value": 50}},
        ],
        "action": {
            "type": "response",
            "params": {
                "status_code": 201,
                "headers": {"Content-Type": "application/json"},
                "body_template": '{"amount": {{ request.json.amount }}}',
            },
        },
    })
    async with running_engine(engine, port):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"http://127.0.0.1:{port}/api/order", json={"amount": 100}
            )
            assert response.status_code == 201
            assert response.json() == {"amount": 100}
            response = await client.post(
                f"http://127.0.0.1:{port}/api/order", json={"amount": 1}
            )
            assert response.status_code == 404


@pytest.mark.asyncio
async def test_ws_reply_echo_push_and_miss(env) -> None:
    config, store, logger = env
    engine = WsEngine(store, logger, config)
    port = config.port("ws")
    await store.create_rule({
        "name": "WS 回复",
        "protocol": "ws",
        "enabled": True,
        "matchers": [{"type": "message_keyword", "params": {"keyword": "ping"}}],
        "action": {"type": "reply", "params": {"payload": "pong"}},
    })
    await store.create_rule({
        "name": "WS 回显",
        "protocol": "ws",
        "enabled": True,
        "matchers": [{"type": "message_keyword", "params": {"keyword": "echo"}}],
        "action": {"type": "echo", "params": {}},
    })
    await store.create_rule({
        "name": "WS 推送",
        "protocol": "ws",
        "enabled": True,
        "matchers": [],
        "action": {"type": "push", "params": {"payload": "tick", "interval_ms": 60}},
    })
    async with running_engine(engine, port):
        async with ws_connect(f"ws://127.0.0.1:{port}") as ws:
            first = await asyncio_wait_for(ws.recv(), 2.0)
            assert "tick" in str(first)
            await ws.send("ping")
            assert await asyncio_wait_for(ws.recv(), 2.0) == "pong"
            await ws.send("echo-me")
            assert await asyncio_wait_for(ws.recv(), 2.0) == "echo-me"
            await ws.send("unknown")
            payload = json.loads(str(await asyncio_wait_for(ws.recv(), 2.0)))
            assert payload["code"] == 404


async def asyncio_wait_for(awaitable, timeout: float):
    """避免测试内到处 import asyncio 的薄封装。"""
    import asyncio

    return await asyncio.wait_for(awaitable, timeout=timeout)
