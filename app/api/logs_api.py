"""日志分页查询 / 筛选 / 原文详情 / 一键回放(P1-02)。"""
from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Body, Request

from app.api import ok
from app.core.models import RuleValidationError

router = APIRouter(tags=["logs"])


@router.get("")
async def list_logs(
    request: Request,
    protocol: str = "",
    keyword: str = "",
    only_missed: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """按时间倒序分页查询日志。

    limit/offset 保留请求原值以兼容既有前端与调用方；effective_limit/effective_offset
    反映服务端实际生效的裁剪结果（上限 1000、负 offset 归零、limit=0 返回空页）。
    """
    logger = request.app.state.logger
    rows = await logger.query(
        protocol=protocol or None,
        keyword=keyword or None,
        only_missed=only_missed,
        limit=limit,
        offset=offset,
    )
    total = await logger.count(protocol or None, keyword or None, only_missed)
    raw_limit = 100 if limit is None else int(limit)
    effective_limit = 0 if raw_limit <= 0 else min(raw_limit, 1000)
    effective_offset = max(0, int(offset or 0))
    return ok(
        {
            "items": rows,
            "total": total,
            "limit": limit,
            "offset": offset,
            "effective_limit": effective_limit,
            "effective_offset": effective_offset,
        }
    )


@router.get("/{log_id}/detail")
async def log_detail(log_id: int, request: Request) -> dict[str, Any]:
    """读取完整请求/响应原文。"""
    logger = request.app.state.logger
    if logger._conn is None:
        raise RuleValidationError("日志服务未初始化")
    cursor = await logger._conn.execute(
        "SELECT log_file, log_offset FROM logs WHERE id=?", (log_id,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuleValidationError("日志不存在")
    detail = await logger.read_detail(row["log_file"], row["log_offset"])
    return ok(detail)


def _build_rule_draft(protocol: str, detail: dict[str, Any]) -> dict[str, Any]:
    """根据日志内容生成可编辑的规则草稿。"""
    req = detail.get("request", {}) or {}
    resp = detail.get("response", {}) or {}
    base: dict[str, Any] = {
        "protocol": protocol,
        "name": f"Replay {detail.get('summary', 'rule')[:40]}",
        "priority": 100,
        "enabled": True,
        "tags": ["replay"],
    }
    if protocol == "http":
        base["matchers"] = [
            {"type": "method", "params": {"methods": [str(req.get("method", "GET"))]}},
            {"type": "path", "params": {"pattern": str(req.get("path", "/"))}},
        ]
        base["action"] = {
            "type": "response",
            "params": {
                "status_code": int(resp.get("status", 200) or 200),
                "headers": {"Content-Type": "application/json; charset=utf-8"},
                "body_template": str(resp.get("body", ""))[:5000],
                "delay_ms": 0,
                "delay_jitter_ms": 0,
                "fault": "none",
            },
        }
    elif protocol == "soap":
        base["matchers"] = [
            {"type": "soap_action", "params": {"value": str(req.get("soap_action", ""))}},
        ]
        base["action"] = {
            "type": "response",
            "params": {"xml_template": str(resp.get("body", ""))[:5000], "delay_ms": 0},
        }
    elif protocol == "ws":
        base["matchers"] = [{"type": "message_keyword", "params": {"keyword": str(req.get("message", ""))[:80]}}]
        base["action"] = {"type": "reply", "params": {"payload": str(resp.get("body", "")), "delay_ms": 0}}
    elif protocol == "tcp":
        base["matchers"] = [{"type": "text_keyword", "params": {"keyword": str(req.get("body", ""))[:40]}}]
        base["action"] = {"type": "reply", "params": {"payload": str(resp.get("body", "")), "mode": "text"}}
    elif protocol == "sql":
        sql = str(detail.get("summary", "SELECT 1"))
        base["matchers"] = [{"type": "sql_pattern", "params": {"pattern": sql[:80], "flags": "I"}}]
        base["action"] = {"type": "sql_result", "params": {"table": "replay_table", "columns": '["id"]', "rows": "[]"}}
    else:
        base["matchers"] = [{"type": "interface", "params": {"value": str(req.get("interface", "*"))}}]
        base["action"] = {"type": "dubbo_result", "params": {"value": '"ok"'}}
    return base


@router.post("/{log_id}/replay")
async def replay_log(log_id: int, request: Request, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """P1-02：读取日志原文，重放 HTTP 请求并返回可导入的规则草稿。"""
    logger = request.app.state.logger
    config = request.app.state.config
    if logger._conn is None:
        raise RuleValidationError("日志服务未初始化")
    cursor = await logger._conn.execute(
        "SELECT log_file, log_offset, protocol FROM logs WHERE id=?", (log_id,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise RuleValidationError("日志不存在")
    detail = await logger.read_detail(row["log_file"], row["log_offset"])
    protocol = str(row["protocol"])
    draft = _build_rule_draft(protocol, detail)
    replay: dict[str, Any] = {"attempted": False}
    if protocol == "http" and body.get("send", True):
        req = detail.get("request", {}) or {}
        url = f"http://127.0.0.1:{config.port('http')}{req.get('path', '/')}"
        params = req.get("query") or {}
        headers = {k: v for k, v in (req.get("headers") or {}).items()
                   if k.lower() not in ("host", "content-length", "accept-encoding")}
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.request(
                    str(req.get("method", "GET")).upper(),
                    url,
                    params=params,
                    headers=headers,
                    content=req.get("body", "").encode("utf-8"),
                )
            replay = {
                "attempted": True,
                "status_code": response.status_code,
                "body": response.text[:5000],
            }
        except Exception as exc:
            replay = {"attempted": True, "error": str(exc)}
    return ok({"replay": replay, "rule_draft": draft})
