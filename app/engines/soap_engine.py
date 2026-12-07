"""SOAP 1.1/1.2 Mock 引擎：SOAPAction 与 Body 首元素双路由 + 动态 WSDL + Fault。"""
from __future__ import annotations

import asyncio
import time
from typing import Any
from xml.sax.saxutils import escape

import uvicorn
from lxml import etree
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from app.core.action import ActionResult
from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import MatchContext, Rule, utc_now
from app.core.rule_store import RuleStore
from app.core.template import render_template
from app.engines.base import BaseEngine
from app.engines.wsdl import build_wsdl

NS_SOAP11 = "http://schemas.xmlsoap.org/soap/envelope/"
NS_SOAP12 = "http://www.w3.org/2003/05/soap-envelope"
METHODS = ["GET", "POST"]


class SoapEngine(BaseEngine):
    """独立监听 8001 的 SOAP 引擎。"""

    protocol = "soap"

    def __init__(self, store: RuleStore, logger: RequestLogger, config: Config) -> None:
        super().__init__(store, logger, config)
        self.port = config.port("soap")
        self.app = Starlette(
            routes=[
                Route("/", self._handle, methods=METHODS),
                Route("/{service:path}", self._handle, methods=METHODS),
            ]
        )
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[Any] | None = None

    async def run(self) -> None:
        self.running = True
        cfg = uvicorn.Config(
            self.app,
            host=self.host,
            port=self.port,
            log_level="warning",
            access_log=False,
            lifespan="off",
        )
        self._server = uvicorn.Server(cfg)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._task = asyncio.create_task(self._server.serve(), name="soap")
        try:
            await self._task
        finally:
            self.running = False

    async def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        self.running = False

    @staticmethod
    def _parse_envelope(raw: bytes) -> tuple[str, str, str]:
        """返回 (soap 版本命名空间, Body 首元素 localname, 解析错误)。"""
        try:
            root = etree.fromstring(raw)
        except (etree.XMLSyntaxError, ValueError) as exc:
            return NS_SOAP11, "", f"XML 解析失败: {exc}"
        namespace = etree.QName(root).namespace or NS_SOAP11
        if namespace not in (NS_SOAP11, NS_SOAP12):
            return NS_SOAP11, "", f"不支持的 SOAP 命名空间: {namespace}"
        body = root.find(f"{{{namespace}}}Body")
        if body is None or len(body) == 0:
            return namespace, "", ""
        first = body[0]
        return namespace, etree.QName(first).localname, ""

    @staticmethod
    def _fault_xml(namespace: str, code: str, message: str, parse_error: str = "") -> str:
        """构造结构正确的 SOAP Fault。"""
        detail = f" ({parse_error})" if parse_error else ""
        if namespace == NS_SOAP12:
            inner = (
                "<soap:Fault>"
                "<soap:Code><soap:Value>soap:Sender</soap:Value></soap:Code>"
                "<soap:Reason><soap:Text xml:lang=\"en\">"
                f"{escape(message)}{escape(detail)}"
                "</soap:Text></soap:Reason>"
                "</soap:Fault>"
            )
        else:
            inner = (
                "<soap:Fault>"
                f"<faultcode>soap:{escape(code or 'Client')}</faultcode>"
                f"<faultstring>{escape(message)}{escape(detail)}</faultstring>"
                "</soap:Fault>"
            )
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<soap:Envelope xmlns:soap="{namespace}"><soap:Body>{inner}</soap:Body></soap:Envelope>'
        )

    @staticmethod
    def _wrap_body(namespace: str, inner: str) -> str:
        """把模板片段包装为完整 SOAP Envelope；已是完整 Envelope 则原样返回。"""
        if "Envelope" in inner[:300]:
            return inner
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<soap:Envelope xmlns:soap="{namespace}"><soap:Body>{inner}</soap:Body></soap:Envelope>'
        )

    def _handle_wsdl(self, request: Request, service: str) -> Response:
        """GET ?wsdl 返回动态生成的 WSDL。"""
        rules = [r for r in self.rules() if not r.matchers or any(
            m.type in ("soap_action", "body_first_element") for m in r.matchers
        )]
        location = str(request.base_url).rstrip("/") + "/" + service
        xml = build_wsdl(service, rules, location=location)
        return Response(content=xml, media_type="text/xml; charset=utf-8")

    def _select_rule(self, ctx: MatchContext, soap_action: str = "") -> Rule | None:
        """按架构约定优先 SOAPAction 路由，缺失时才用 Body 首元素路由。

        当 SOAPAction 存在时：第一轮只考虑含 soap_action 匹配器的规则，并忽略
        同规则内的 body_first_element 条件；第二轮才回退到纯 Body 路由规则。
        """
        rules = self.rules()

        def matches(rule: Rule, ignore_body: bool = False) -> bool:
            return all(
                matcher.match(ctx)
                for matcher in rule.matchers
                if not (ignore_body and matcher.type == "body_first_element")
            )

        if soap_action:
            action_rules = [
                rule for rule in rules
                if any(matcher.type == "soap_action" for matcher in rule.matchers)
            ]
            for rule in action_rules:
                if matches(rule, ignore_body=True):
                    return rule
            action_ids = {id(rule) for rule in action_rules}
            fallback_rules = [rule for rule in rules if id(rule) not in action_ids]
        else:
            fallback_rules = rules
        for rule in fallback_rules:
            if matches(rule):
                return rule
        return None

    async def _handle(self, request: Request) -> Response:
        """SOAP 请求与 WSDL 请求统一入口。"""
        started = time.perf_counter()
        service = request.path_params.get("service", "MockService") or "MockService"
        if request.method == "GET" or "wsdl" in request.query_params:
            return self._handle_wsdl(request, service)

        raw = await request.body()
        namespace, first_element, parse_error = self._parse_envelope(raw)
        soap_action = request.headers.get("soapaction", "")
        ctx = MatchContext(
            protocol="soap",
            request_meta={
                "path": request.url.path,
                "method": request.method,
                "service": service,
                "soap_action": soap_action,
                "body_first_element": first_element,
                "headers": dict(request.headers),
                "client": request.client.host if request.client else "",
            },
            raw_payload=raw,
            variables={},
        )
        rule: Rule | None = None
        result: ActionResult | None = None
        try:
            # 畸形 XML 优先返回 Fault，不参与任何规则（含 matchers=[] 兜底规则）匹配
            if parse_error:
                xml = self._fault_xml(namespace, "Client", "Invalid SOAP request", parse_error)
                status = 500
            else:
                rule = self._select_rule(ctx, soap_action)
            if rule is None and not parse_error:
                xml = self._fault_xml(namespace, "Client", "No mock rule matched")
                status = 500
            elif rule is not None:
                ctx.variables["__call_index"] = rule.hit_count + 1
                result = await rule.action.execute(ctx)
                if result.kind == "disconnect":
                    xml = self._fault_xml(namespace, "Server", "injected disconnect")
                    status = 500
                elif result.kind == "timeout":
                    await asyncio.sleep(min(float(result.params.get("timeout_ms", 15000)) / 1000, 60))
                    xml = self._fault_xml(namespace, "Server", "injected timeout")
                    status = 500
                elif result.kind == "dubbo_exception" or rule.action.type == "fault":
                    code = str(result.params.get("faultcode", "Client"))
                    message = str(result.params.get("faultstring", result.payload or "Mock fault"))
                    xml = self._fault_xml(namespace, code, message)
                    status = 500
                else:
                    template = result.params.get("xml_template") or result.body
                    rendered = render_template(str(template), ctx)
                    xml = self._wrap_body(namespace, rendered)
                    status = int(result.status_code or 200)
        except Exception as exc:
            xml = self._fault_xml(namespace, "Server", str(exc))
            status = 500
            result = ActionResult(kind="response", status_code=500)

        media_type = "application/soap+xml" if namespace == NS_SOAP12 else "text/xml"
        response = Response(content=xml, status_code=status, media_type=f"{media_type}; charset=utf-8")
        latency = int((time.perf_counter() - started) * 1000)
        await self._log(
            ts=utc_now(),
            source=ctx.meta("client", ""),
            service=service,
            summary=f"{soap_action or first_element or 'SOAP'} @ {service}",
            hit=rule is not None,
            rule_id=rule.id if rule else None,
            rule_name=rule.name if rule else None,
            latency_ms=latency,
            request={
                "soap_action": soap_action,
                "body_first_element": first_element,
                "headers": ctx.meta("headers"),
                "body": raw.decode("utf-8", errors="replace")[:10000],
            },
            response={"status": status, "body": xml[:10000]},
            fault=result.params.get("fault") if result and result.params else None,
        )
        if rule is not None:
            await self.store.incr_hit(rule.id)
        return response
