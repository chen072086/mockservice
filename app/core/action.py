"""动作执行：延迟/抖动注入、超时与断连、5xx、模板渲染、回显、推送、场景化序列。"""
from __future__ import annotations

import asyncio
import json
import random
from typing import Any

from .models import Action, ActionResult, MatchContext
from .template import render_template

_FAULT_KINDS = {"timeout", "disconnect", "5xx", "error"}


def _number(value: Any, default: float = 0.0) -> float:
    """安全转换数值参数。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _select_sequence(params: dict[str, Any], ctx: MatchContext) -> dict[str, Any]:
    """P1-04：按调用次数从 sequence 中挑选本轮响应参数。"""
    sequence = params.get("sequence")
    if not isinstance(sequence, list) or not sequence:
        return params
    call_index = ctx.variables.get("__call_index", 1)
    try:
        call_index = int(call_index)
    except (TypeError, ValueError):
        call_index = 1
    chosen: dict[str, Any] | None = None
    for item in sequence:
        if isinstance(item, dict):
            try:
                if int(item.get("index", -1)) == call_index:
                    chosen = item
                    break
            except (TypeError, ValueError):
                continue
    if chosen is None:
        # 未显式配置的次数重复最后一个场景
        for item in reversed(sequence):
            if isinstance(item, dict):
                chosen = item
                break
    merged = dict(params)
    if chosen:
        for key, value in chosen.items():
            if key != "index" and value not in (None, ""):
                merged[key] = value
    return merged


async def execute_action(action: Action, ctx: MatchContext) -> ActionResult:
    """执行动作并返回 ActionResult，包含延迟注入与异常注入。"""
    params = _select_sequence(dict(action.params or {}), ctx)
    action_type = str(action.type or "response").lower()

    delay_ms = _number(params.get("delay_ms", 0), 0.0)
    jitter_ms = _number(params.get("delay_jitter_ms", 0), 0.0)
    total_delay = max(0.0, delay_ms + random.uniform(0.0, jitter_ms))
    if total_delay > 0:
        await asyncio.sleep(total_delay / 1000.0)

    fault = str(params.get("fault", "") or "").strip().lower()
    if fault == "none":
        fault = ""

    if action_type == "fault" and not fault:
        fault = "timeout"
    if fault in _FAULT_KINDS:
        kind = "response" if fault == "5xx" else fault
        result = ActionResult(kind=kind, params=params)
        if kind == "response":
            # 5xx 注入必须真正产生 5xx，忽略规则里可能残留的 200 状态码
            configured = int(_number(params.get("status_code", 503), 503))
            result.status_code = configured if 500 <= configured <= 599 else 503
            result.headers = {"Content-Type": "application/json; charset=utf-8"}
            result.body = json.dumps(
                {"error": "injected 5xx fault", "fault": "5xx"}, ensure_ascii=False
            )
        elif kind == "error":
            result.status_code = 500
            result.headers = {"Content-Type": "application/json; charset=utf-8"}
            result.body = json.dumps({"error": "injected error"}, ensure_ascii=False)
        return result

    if action_type == "timeout":
        return ActionResult(kind="timeout", params=params)
    if action_type == "disconnect":
        return ActionResult(kind="disconnect", params=params)

    if action_type == "echo":
        payload = ctx.meta("message", ctx.raw_payload)
        return ActionResult(kind="echo", payload=payload, params=params)

    if action_type == "push":
        payload = render_template(str(params.get("payload", "")), ctx)
        return ActionResult(kind="push", payload=payload, params=params)

    if action_type == "dubbo_result":
        raw_value = params.get("value", "")
        if isinstance(raw_value, str):
            try:
                raw_value = json.loads(raw_value)
            except ValueError:
                pass
        return ActionResult(kind="dubbo_result", payload=raw_value, params=params)

    if action_type == "dubbo_exception":
        return ActionResult(
            kind="dubbo_exception", payload=str(params.get("message", "mock exception")), params=params
        )

    if action_type == "sql_result":
        return ActionResult(kind="sql_result", payload=params, params=params)

    if action_type == "reply":
        payload = render_template(str(params.get("payload", "")), ctx)
        return ActionResult(kind="reply", payload=payload, params=params)

    # 默认 response（HTTP 与 SOAP 复用，SOAP 引擎自行包装 Envelope）
    headers_raw = params.get("headers", {})
    if isinstance(headers_raw, str):
        try:
            headers_raw = json.loads(headers_raw) if headers_raw.strip() else {}
        except ValueError:
            headers_raw = {}
    headers = {str(k): str(v) for k, v in dict(headers_raw or {}).items()}
    body = render_template(str(params.get("body_template", "")), ctx)
    if not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/json; charset=utf-8"
    try:
        status_code = int(params.get("status_code", 200))
    except (TypeError, ValueError):
        status_code = 200
    return ActionResult(
        kind="response",
        status_code=status_code,
        headers=headers,
        body=body,
        params=params,
    )
