"""规则 CRUD / 启停 / 排序 / 试算(P1-01) / 命中统计 / 元数据。"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Request

from app.api import ok
from app.core.action import Action
from app.core.models import (
    ACTION_REGISTRY,
    MATCHER_REGISTRY,
    PROTOCOLS,
    ActionResult,
    MatchContext,
    RuleValidationError,
)
from app.core.rule_store import RuleStore

router = APIRouter(tags=["rules"])


def _store(request: Request) -> RuleStore:
    return request.app.state.store


@router.get("")
async def list_rules(request: Request, protocol: str = "") -> dict[str, Any]:
    """列出规则，可按协议过滤。"""
    store = _store(request)
    return ok([r.to_dict() for r in store.list_rules(protocol or None)])


@router.get("/meta")
async def get_meta(request: Request) -> dict[str, Any]:
    """返回协议与 matcher/action 注册表，供前端动态渲染表单。"""
    config = request.app.state.config
    return ok(
        {
            "protocols": list(PROTOCOLS),
            "matchers": MATCHER_REGISTRY,
            "actions": ACTION_REGISTRY,
            "ports": dict(config.ports),
        }
    )


@router.get("/stats")
async def get_stats(request: Request) -> dict[str, Any]:
    """规则命中统计看板（P1-09）。"""
    store = _store(request)
    rules = [r.to_dict() for r in store.list_rules()]
    rules.sort(key=lambda r: r["hit_count"], reverse=True)
    return ok(
        {
            "by_protocol": store.stats(),
            "top_hit": rules[:10],
            "never_hit": [r for r in rules if r["hit_count"] == 0][:10],
            "version": store.version(),
        }
    )


@router.post("")
async def create_rule(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """新建规则。"""
    rule = await _store(request).create_rule(body)
    return ok(rule.to_dict(), "规则已创建并立即生效")


@router.put("/{rule_id}")
async def update_rule(
    rule_id: str, request: Request, body: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    """更新规则。"""
    rule = await _store(request).update_rule(rule_id, body)
    return ok(rule.to_dict(), "规则已更新并立即生效")


@router.delete("/{rule_id}")
async def delete_rule(rule_id: str, request: Request) -> dict[str, Any]:
    """删除规则。"""
    await _store(request).delete_rule(rule_id)
    return ok(None, "规则已删除")


@router.post("/{rule_id}/toggle")
async def toggle_rule(
    rule_id: str, request: Request, body: dict[str, Any] = Body(default={})
) -> dict[str, Any]:
    """启用 / 禁用规则。"""
    enabled = bool(body.get("enabled", True))
    rule = await _store(request).toggle(rule_id, enabled)
    if rule is None:
        raise RuleValidationError("规则不存在", "id")
    return ok(rule.to_dict(), "状态已更新")


@router.post("/reset-hits")
async def reset_hits(request: Request) -> dict[str, Any]:
    """清空命中统计。"""
    await _store(request).reset_hits()
    return ok(None, "命中统计已清空")


def _context_from_sample(protocol: str, sample: dict[str, Any]) -> MatchContext:
    """把试算样例转换成统一 MatchContext。"""
    sample = dict(sample or {})
    raw = sample.get("body") or sample.get("message") or sample.get("payload") or sample.get("sql") or ""
    if isinstance(raw, (dict, list)):
        raw = json.dumps(raw, ensure_ascii=False)
    payload = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    meta: dict[str, Any] = {
        "path": sample.get("path", "/"),
        "method": str(sample.get("method", "GET")).upper(),
        "query": sample.get("query", {}),
        "headers": sample.get("headers", {}),
        "message": sample.get("message", str(raw)),
        "soap_action": sample.get("soap_action", ""),
        "body_first_element": sample.get("body_first_element", ""),
        "interface": sample.get("interface", ""),
        "param_types": sample.get("param_types", ""),
        "sql": sample.get("sql", str(raw)),
        "service": sample.get("service", "MockService"),
    }
    if protocol == "tcp" and sample.get("hex"):
        try:
            payload = bytes.fromhex(str(sample["hex"]).replace(" ", ""))
        except ValueError:
            payload = b""
    return MatchContext(protocol=protocol, request_meta=meta, raw_payload=payload, variables={})


@router.post("/dry-run")
async def dry_run(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """P1-01：输入样例请求，预演规则是否命中及响应内容。"""
    rule_data = body.get("rule") or {}
    sample = body.get("sample") or {}
    from app.core.models import Rule

    rule = Rule.from_dict(rule_data)
    ctx = _context_from_sample(rule.protocol, sample)
    details: list[dict[str, Any]] = []
    for matcher in rule.matchers:
        details.append(
            {"type": matcher.type, "summary": matcher.summary(), "matched": matcher.match(ctx)}
        )
    matched = all(item["matched"] for item in details) if details else True
    preview: dict[str, Any] = {"kind": "none", "body": ""}
    if matched:
        no_delay = Action(
            type=rule.action.type,
            params={**rule.action.params, "delay_ms": 0, "delay_jitter_ms": 0},
        )
        result: ActionResult = await no_delay.execute(ctx)
        preview = {
            "kind": result.kind,
            "status_code": result.status_code,
            "headers": result.headers,
            "body": result.body,
            "payload": result.payload,
        }
    return ok(
        {
            "matched": matched,
            "matchers": details,
            "preview": preview,
            "variables": ctx.variables,
        }
    )
