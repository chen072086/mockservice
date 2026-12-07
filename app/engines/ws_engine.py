"""WebSocket 引擎：消息匹配回复 / 回显 / 定时推送 / ping-pong 心跳保活。"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

try:  # websockets >= 12 新 API
    from websockets.asyncio.server import serve as ws_serve
except ImportError:  # pragma: no cover - 旧版本兼容
    from websockets.legacy.server import serve as ws_serve  # type: ignore[assignment]

from app.core.action import ActionResult
from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import MatchContext, Rule, utc_now
from app.core.rule_store import RuleStore
from app.core.template import render_template
from app.engines.base import BaseEngine


def _ws_path(ws: Any) -> str:
    """兼容新旧 websockets API 获取连接路径。"""
    request = getattr(ws, "request", None)
    if request is not None:
        return str(getattr(request, "path", "/"))
    return str(getattr(ws, "path", "/"))


class WsEngine(BaseEngine):
    """独立端口的 WebSocket Mock 服务。"""

    protocol = "ws"

    def __init__(self, store: RuleStore, logger: RequestLogger, config: Config) -> None:
        super().__init__(store, logger, config)
        self.port = config.port("ws")
        self._server: Any = None

    async def run(self) -> None:
        self.running = True
        self._server = await ws_serve(
            self._handler,
            self.host,
            self.port,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        )
        try:
            await self._server.wait_closed()
        finally:
            self.running = False

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
        self.running = False

    def _context(self, ws: Any, message: Any, path: str) -> MatchContext:
        """构造消息上下文。"""
        if isinstance(message, bytes):
            raw = message
            text = message.decode("utf-8", errors="replace")
        else:
            text = str(message)
            raw = text.encode("utf-8")
        client = getattr(ws, "remote_address", None)
        source = f"{client[0]}:{client[1]}" if client else ""
        return MatchContext(
            protocol="ws",
            request_meta={
                "path": path,
                "method": "WS",
                "message": text,
                "headers": dict(getattr(getattr(ws, "request", None), "headers", {}) or {}),
                "client": source,
            },
            raw_payload=raw,
            variables={"session": {}},
        )

    def _select_rule(self, ctx: MatchContext) -> Rule | None:
        """选择第一条命中的非 push 规则。"""
        for rule in self.rules():
            if rule.action.type == "push":
                continue
            if all(matcher.match(ctx) for matcher in rule.matchers):
                return rule
        return None

    async def _push_loop(self, ws: Any, rule: Rule, ctx: MatchContext, stop: asyncio.Event) -> None:
        """P1-07：按间隔向连接常驻推送预设报文。"""
        try:
            interval = max(50, int(rule.action.params.get("interval_ms", 1000)))
        except (TypeError, ValueError):
            interval = 1000
        template = str(rule.action.params.get("payload", ""))
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval / 1000.0)
                break
            except asyncio.TimeoutError:
                pass
            try:
                payload = render_template(template, ctx)
                await ws.send(payload)
                await self.store.incr_hit(rule.id)
                await self._log(
                    source=ctx.meta("client", ""),
                    summary=f"PUSH {template[:40]}",
                    hit=True,
                    rule_id=rule.id,
                    rule_name=rule.name,
                    latency_ms=0,
                    request={"event": "push", "path": ctx.meta("path")},
                    response={"payload": payload[:2000]},
                )
            except Exception:
                break

    async def _handler(self, ws: Any, *args: Any) -> None:
        """单个 WebSocket 连接生命周期。"""
        path = _ws_path(ws)
        connect_ctx = self._context(ws, "", path)
        stop = asyncio.Event()
        push_tasks: list[asyncio.Task[Any]] = []
        for rule in self.rules():
            if rule.action.type == "push":
                push_tasks.append(
                    asyncio.create_task(
                        self._push_loop(ws, rule, connect_ctx, stop), name=f"ws-push-{rule.id[:8]}"
                    )
                )
        try:
            async for message in ws:
                started = time.perf_counter()
                ctx = self._context(ws, message, path)
                rule = self._select_rule(ctx)
                reply = ""
                try:
                    if rule is None:
                        reply = json.dumps(
                            {"code": 404, "message": "No mock rule matched"}, ensure_ascii=False
                        )
                    else:
                        ctx.variables["__call_index"] = rule.hit_count + 1
                        result: ActionResult = await rule.action.execute(ctx)
                        if result.kind == "echo":
                            payload = result.payload
                            reply = payload if isinstance(payload, str) else ctx.meta("message", "")
                        elif result.kind == "disconnect":
                            stop.set()
                            break
                        elif result.kind == "timeout":
                            await asyncio.sleep(min(float(result.params.get("timeout_ms", 15000)) / 1000, 60))
                            continue
                        else:
                            reply = str(result.payload if result.payload is not None else result.body)
                    await ws.send(reply)
                except Exception as exc:
                    reply = json.dumps({"code": 500, "message": str(exc)}, ensure_ascii=False)
                    try:
                        await ws.send(reply)
                    except Exception:
                        break
                latency = int((time.perf_counter() - started) * 1000)
                await self._log(
                    ts=utc_now(),
                    source=ctx.meta("client", ""),
                    summary=str(ctx.meta("message", ""))[:120],
                    hit=rule is not None,
                    rule_id=rule.id if rule else None,
                    rule_name=rule.name if rule else None,
                    latency_ms=latency,
                    request={"event": "message", "path": path, "message": ctx.meta("message", "")},
                    response={"payload": str(reply)[:10000]},
                )
                if rule is not None:
                    await self.store.incr_hit(rule.id)
        except Exception:
            pass
        finally:
            stop.set()
            for task in push_tasks:
                task.cancel()
            await asyncio.gather(*push_tasks, return_exceptions=True)
