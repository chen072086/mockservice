"""管理端 API 包：统一响应包装与错误响应。"""
from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse


def ok(data: Any = None, message: str = "ok") -> dict[str, Any]:
    """成功响应体。"""
    return {"code": 0, "data": data, "message": message}


def fail(code: int, message: str, data: Any = None, status_code: int = 200) -> JSONResponse:
    """失败响应体（HTTP 状态码默认 200，业务错误码在 body 中）。"""
    return JSONResponse(
        status_code=status_code,
        content={"code": code, "data": data, "message": message},
    )
