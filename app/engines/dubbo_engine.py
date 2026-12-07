"""Dubbo 直连引擎：协议头解析 → Hessian 反序列化 → 三级匹配 → Hessian 应答。"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from app.core.action import ActionResult
from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import MatchContext, Rule, utc_now
from app.core.rule_store import RuleStore
from app.engines.base import BaseEngine
from app.engines.dubbo_protocol import (
    HEADER_SIZE,
    STATUS_BAD_REQUEST,
    STATUS_SERVER_ERROR,
    DubboHeader,
    DubboRequest,
    decode_header,
    decode_request_body,
    encode_response,
    encode_response_body,
)
from app.engines.hessian_lite import HessianError


class DubboEngine(BaseEngine):
    """监听 20880 的简化 Dubbo 服务（无注册中心）。"""

    protocol = "dubbo"

    def __init__(self, store: RuleStore, logger: RequestLogger, config: Config) -> None:
        super().__init__(store, logger, config)
        self.port = config.port("dubbo")
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[asyncio.StreamWriter] = set()

    async def run(self) -> None:
        self._server = await asyncio.start_server(self._handle_conn, self.host, self.port)
        self.running = True
        try:
            async with self._server:
                await self._server.serve_forever()
        finally:
            self.running = False

    async def stop(self) -> None:
        for writer in list(self._connections):
            try:
                writer.close()
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=3)
            except Exception:
                pass
        self.running = False

    @staticmethod
    def _context(request: DubboRequest, header: DubboHeader, source: str) -> MatchContext:
        """构造 Dubbo 请求上下文。"""
        return MatchContext(
            protocol="dubbo",
            request_meta={
                "path": request.service,
                "method": request.method,
                "interface": request.service,
                "service_version": request.service_version,
                "param_types": request.param_types,
                "version": request.version,
                "args": request.args,
                "source": source,
                "client": source,
            },
            raw_payload=str(request.args).encode("utf-8"),
            variables={"session": {}},
        )

    @staticmethod
    def _match(rule: Rule, ctx: MatchContext) -> bool:
        """接口 → 方法 → 参数类型三级匹配。"""
        return all(matcher.match(ctx) for matcher in rule.matchers)

    def _select_rule(self, ctx: MatchContext) -> Rule | None:
        for rule in self.rules():
            if self._match(rule, ctx):
                return rule
        return None

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """处理单个 Dubbo 长连接上的多个请求。"""
        peer = writer.get_extra_info("peername")
        source = f"{peer[0]}:{peer[1]}" if peer else "unknown"
        self._connections.add(writer)
        try:
            while True:
                try:
                    header_bytes = await reader.readexactly(HEADER_SIZE)
                except asyncio.IncompleteReadError:
                    break
                try:
                    header = decode_header(header_bytes)
                except ValueError as exc:
                    await self._log_error(source, str(exc))
                    break
                body = await reader.readexactly(header.body_length) if header.body_length else b""

                # 心跳事件：原样回复事件响应，body 为空
                if header.is_event:
                    writer.write(encode_response(header.request_id, b"", event=True))
                    await writer.drain()
                    continue

                started = time.perf_counter()
                rule: Rule | None = None
                try:
                    request = decode_request_body(body)
                    ctx = self._context(request, header, source)
                    rule = self._select_rule(ctx)
                    if rule is None:
                        body_out = encode_response_body(
                            exception="No mock rule matched for "
                            f"{request.service}.{request.method}{request.param_types}"
                        )
                        writer.write(encode_response(header.request_id, body_out, status=STATUS_BAD_REQUEST))
                        summary = f"{request.service}.{request.method}{request.param_types}"
                    else:
                        ctx.variables["__call_index"] = rule.hit_count + 1
                        result: ActionResult = await rule.action.execute(ctx)
                        if result.kind == "dubbo_exception":
                            body_out = encode_response_body(exception=str(result.payload))
                        else:
                            body_out = encode_response_body(result.payload)
                        writer.write(encode_response(header.request_id, body_out))
                        summary = f"{request.service}.{request.method}{request.param_types}"
                    await writer.drain()
                except (ValueError, HessianError, RuntimeError) as exc:
                    body_out = encode_response_body(exception=f"Mock decode error: {exc}")
                    writer.write(encode_response(header.request_id, body_out, status=STATUS_SERVER_ERROR))
                    await writer.drain()
                    summary = f"<decode error: {exc}>"
                except Exception as exc:
                    body_out = encode_response_body(exception=f"Mock error: {exc}")
                    writer.write(encode_response(header.request_id, body_out, status=STATUS_SERVER_ERROR))
                    await writer.drain()
                    summary = f"<error: {exc}>"

                latency = int((time.perf_counter() - started) * 1000)
                await self._log(
                    ts=utc_now(),
                    source=source,
                    summary=summary[:200],
                    hit=rule is not None,
                    rule_id=rule.id if rule else None,
                    rule_name=rule.name if rule else None,
                    latency_ms=latency,
                    request={"header": vars(header), "body_hex": body[:4000].hex()},
                    response={"body_hex": body_out[:4000].hex()},
                )
                if rule is not None:
                    await self.store.incr_hit(rule.id)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            await self._log_error(source, str(exc))
        finally:
            self._connections.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def _log_error(self, source: str, message: str) -> None:
        """记录协议级错误。"""
        await self._log(
            source=source,
            summary=f"Dubbo protocol error: {message}",
            hit=False,
            latency_ms=0,
            request={"event": "error"},
            response={},
        )
