"""Jinja2 模板渲染：把请求变量注入到响应 Body / XML / 推送内容中。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from jinja2 import BaseLoader, Environment, Undefined

from .models import MatchContext

_ENVIRONMENT = Environment(
    loader=BaseLoader(),
    autoescape=False,
    undefined=Undefined,
    keep_trailing_newline=True,
)


def build_request_view(ctx: MatchContext) -> SimpleNamespace:
    """把 MatchContext 转成模板中可直接点号访问的 request 对象。"""
    meta = ctx.request_meta or {}
    body_text = ctx.text
    try:
        body_json = json.loads(body_text)
    except (ValueError, TypeError):
        body_json = None
    return SimpleNamespace(
        protocol=ctx.protocol,
        path=meta.get("path", ""),
        method=meta.get("method", ""),
        query=meta.get("query", {}),
        headers=meta.get("headers", {}),
        path_params=ctx.variables.get("path_params", {}),
        body=body_text,
        json=body_json,
        raw=ctx.raw_payload,
        message=meta.get("message", body_text),
        sql=meta.get("sql", ""),
        service=meta.get("service", ""),
        interface=meta.get("interface", ""),
        client=meta.get("client", ""),
        variables=ctx.variables,
        call_index=ctx.variables.get("__call_index", 1),
    )


def render_template(template: str, ctx: MatchContext | None = None, **extra: Any) -> str:
    """渲染模板；渲染失败时返回原始模板文本，保证 Mock 主流程不中断。"""
    if template is None:
        return ""
    text = str(template)
    if "{{" not in text and "{%" not in text:
        return text
    try:
        request = build_request_view(ctx) if ctx is not None else SimpleNamespace()
        values: dict[str, Any] = dict(extra)
        if ctx is not None:
            values.update(ctx.variables)
        values["request"] = request
        return _ENVIRONMENT.from_string(text).render(**values)
    except Exception:
        return text


def render_bytes(template: str, ctx: MatchContext | None = None, **extra: Any) -> bytes:
    """渲染模板并编码为 UTF-8 字节。"""
    return render_template(template, ctx, **extra).encode("utf-8")
