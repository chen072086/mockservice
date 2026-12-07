"""HTTP/HTTPS Mock 引擎：Starlette catch-all 接管任意路径与方法，双端口共用规则。"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from app.core.action import ActionResult
from app.core.certs import ensure_self_signed_cert
from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import MatchContext, Rule, utc_now
from app.core.rule_store import RuleStore
from app.engines.base import BaseEngine

METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]


class HttpEngine(BaseEngine):
    """HTTP 8000 + HTTPS 8443 双监听引擎。"""

    protocol = "http"
    _FAULT_HEADER = "X-Mock-Fault"

    def __init__(self, store: RuleStore, logger: RequestLogger, config: Config) -> None:
        super().__init__(store, logger, config)
        self.port = config.port("http")
        self.https_port = config.port("https")
        self.app = Starlette(
            routes=[
                Route("/", self._handle, methods=METHODS),
                Route("/{path:path}", self._handle, methods=METHODS),
            ]
        )
        self._servers: list[uvicorn.Server] = []
        self._tasks: list[asyncio.Task[Any]] = []

    @staticmethod
    def _no_signal(server: uvicorn.Server) -> None:
        """多 Server 同循环时禁用内部信号处理器，统一由 main.py 管理。"""

    async def run(self) -> None:
        self.running = True
        listeners: list[tuple[int, str | None, str | None]] = [
            (self.port, None, None)
        ]
        if self.config.ssl.get("auto_generate", True):
            try:
                cert, key = ensure_self_signed_cert(
                    self.config.resolve_path(str(self.config.ssl.get("cert", "certs/server.crt"))),
                    self.config.resolve_path(str(self.config.ssl.get("key", "certs/server.key"))),
                )
                listeners.append((self.https_port, str(cert), str(key)))
            except Exception as exc:
                print(f"[http] HTTPS 证书生成失败，仅启动 HTTP: {exc}")

        for port, cert_file, key_file in listeners:
            cfg = uvicorn.Config(
                self.app,
                host=self.host,
                port=port,
                log_level="warning",
                access_log=False,
                lifespan="off",
                ssl_certfile=cert_file,
                ssl_keyfile=key_file,
            )
            server = uvicorn.Server(cfg)
            server.install_signal_handlers = lambda: self._no_signal(server)  # type: ignore[method-assign]
            self._servers.append(server)
            self._tasks.append(asyncio.create_task(server.serve(), name=f"http-{port}"))
        try:
            await asyncio.gather(*self._tasks)
        finally:
            self.running = False

    async def stop(self) -> None:
        for server in self._servers:
            server.should_exit = True
        self.running = False

    def _build_context(self, request: Request, body: bytes) -> MatchContext:
        """从 Starlette Request 构造统一上下文。"""
        try:
            parsed_json = json.loads(body.decode("utf-8")) if body else None
        except (ValueError, UnicodeDecodeError):
            parsed_json = None
        client = request.client.host if request.client else ""
        return MatchContext(
            protocol="http",
            request_meta={
                "path": request.url.path,
                "method": request.method.upper(),
                "query": dict(request.query_params),
                "headers": dict(request.headers),
                "json": parsed_json,
                "client": client,
            },
            raw_payload=body,
            variables={"path_params": {}},
        )

    def _select_rule(self, ctx: MatchContext) -> Rule | None:
        """按优先级逐条匹配规则，全部 matcher 满足即命中。"""
        for rule in self.rules():
            if all(matcher.match(ctx) for matcher in rule.matchers):
                return rule
        return None

    @staticmethod
    def _fault_response(result: ActionResult) -> Response | None:
        """把 timeout / disconnect 动作转换为可返回的 HTTP 响应。"""
        if result.kind == "timeout":
            timeout_s = min(float(result.params.get("timeout_ms", 15000)) / 1000.0, 60.0)
            return Response(
                content=json.dumps({"error": "injected timeout"}, ensure_ascii=False),
                status_code=504,
                headers={"Content-Type": "application/json; charset=utf-8",
                         HttpEngine._FAULT_HEADER: "timeout"},
            )
        if result.kind == "disconnect":
            return Response(
                content=b"",
                status_code=499,
                headers={HttpEngine._FAULT_HEADER: "disconnect"},
            )
        return None

    async def _handle(self, request: Request) -> Response:
        """catch-all 处理函数。"""
        started = time.perf_counter()
        body = await request.body()
        ctx = self._build_context(request, body)
        rule = self._select_rule(ctx)
        result: ActionResult | None = None
        try:
            if rule is not None:
                ctx.variables["__call_index"] = rule.hit_count + 1
                result = await rule.action.execute(ctx)
                if result.kind == "timeout":
                    await asyncio.sleep(
                        min(float(result.params.get("timeout_ms", 15000)) / 1000.0, 60.0)
                    )
                fault_response = self._fault_response(result)
                if fault_response is not None:
                    response = fault_response
                else:
                    response = Response(
                        content=result.body.encode("utf-8"),
                        status_code=result.status_code,
                        headers=result.headers,
                    )
            else:
                result = ActionResult(
                    kind="response",
                    status_code=404,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    body=json.dumps(
                        {"code": 404, "message": "No mock rule matched"}, ensure_ascii=False
                    ),
                )
                response = Response(
                    content=result.body.encode("utf-8"),
                    status_code=404,
                    headers=result.headers,
                )
        except Exception as exc:
            result = ActionResult(kind="response", status_code=500)
            response = Response(
                content=json.dumps({"code": 500, "message": str(exc)}, ensure_ascii=False),
                status_code=500,
                headers={"Content-Type": "application/json; charset=utf-8"},
            )

        latency = int((time.perf_counter() - started) * 1000)
        # timeout 场景实际等待时间由客户端超时决定，这里只记录已等待时间
        if rule is not None and result is not None:
            ctx.variables["__call_index"] = rule.hit_count + 1
        await self._log(
            ts=utc_now(),
            source=ctx.meta("client", ""),
            summary=f"{ctx.meta('method')} {ctx.meta('path')}",
            hit=rule is not None,
            rule_id=rule.id if rule else None,
            rule_name=rule.name if rule else None,
            latency_ms=latency,
            request={
                "method": ctx.meta("method"),
                "path": ctx.meta("path"),
                "query": ctx.meta("query"),
                "headers": ctx.meta("headers"),
                "body": ctx.text[:10000],
            },
            response={"status": response.status_code, "body": (result.body if result else "")[:10000]},
            fault=result.params.get("fault") if result and result.params else None,
        )
        if rule is not None:
            await self.store.incr_hit(rule.id)
        return response
