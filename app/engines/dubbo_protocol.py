"""Dubbo 16 字节协议头编解码 + Hessian 请求体/响应体打包（仅直连模式）。"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any

from app.engines.hessian_lite import HessianError, decode_all, encode

MAGIC = 0xDABB
FLAG_REQUEST = 0x80
FLAG_TWOWAY = 0x40
FLAG_EVENT = 0x20
SERIALIZATION_HESSIAN2 = 0x02

STATUS_OK = 20
STATUS_CLIENT_TIMEOUT = 30
STATUS_SERVER_TIMEOUT = 40
STATUS_SERVER_ERROR = 50
STATUS_BAD_REQUEST = 60

# Dubbo 响应标记是 Hessian2 编码的 int（writeByte），不是裸字节。
RESPONSE_WITH_EXCEPTION = 0
RESPONSE_VALUE = 1
RESPONSE_NULL_VALUE = 2

HEADER_SIZE = 16


@dataclass
class DubboHeader:
    """Dubbo 协议头。"""

    magic: int
    flag: int
    status: int
    request_id: int
    body_length: int
    serialization: int = SERIALIZATION_HESSIAN2

    @property
    def is_request(self) -> bool:
        return bool(self.flag & FLAG_REQUEST)

    @property
    def is_event(self) -> bool:
        return bool(self.flag & FLAG_EVENT)

    @property
    def is_twoway(self) -> bool:
        return bool(self.flag & FLAG_TWOWAY)


@dataclass
class DubboRequest:
    """Dubbo 请求体（Hessian2 顺序反序列化结果）。"""

    version: str = "2.0.2"
    service: str = ""
    service_version: str = "0.0.0"
    method: str = ""
    param_types: str = ""
    args: list[Any] = field(default_factory=list)


def encode_header(
    request_id: int,
    body_length: int,
    *,
    request: bool = False,
    event: bool = False,
    twoway: bool = True,
    status: int = STATUS_OK,
    serialization: int = SERIALIZATION_HESSIAN2,
) -> bytes:
    """生成 16 字节 Dubbo 协议头。"""
    flag = serialization & 0x0F
    if request:
        flag |= FLAG_REQUEST
        if twoway:
            flag |= FLAG_TWOWAY
    if event:
        flag |= FLAG_EVENT
    return struct.pack(">HBBQI", MAGIC, flag, status & 0xFF, request_id, body_length)


def decode_header(data: bytes) -> DubboHeader:
    """解析 16 字节 Dubbo 协议头，非法数据抛 ValueError。"""
    if len(data) < HEADER_SIZE:
        raise ValueError(f"Dubbo 协议头不足 {HEADER_SIZE} 字节")
    magic, flag, status, request_id, body_length = struct.unpack(">HBBQI", data[:HEADER_SIZE])
    if magic != MAGIC:
        raise ValueError(f"非法 Dubbo 魔数: 0x{magic:04x}")
    return DubboHeader(
        magic=magic,
        flag=flag,
        status=status,
        request_id=request_id,
        body_length=body_length,
        serialization=flag & 0x0F,
    )


def decode_request_body(data: bytes) -> DubboRequest:
    """解析 Hessian2 请求体，兼容直连调用与 Dubbo 3 泛化 $invoke。"""
    values = decode_all(data)
    strings = [str(v) for v in values[:5]]
    strings += [""] * (5 - len(strings))

    # Dubbo 3 泛化调用体：version/service/serviceVersion/$invoke/signature/method/args/types/attachments
    # signature 由三段组成：<实际方法参数类型> + [Ljava/lang/String; + [Ljava/lang/Object;
    if strings[3] == "$invoke":
        signature = strings[4]
        param_types = signature.split("[Ljava/lang/String;", 1)[0]
        if not param_types and len(values) > 7 and isinstance(values[7], list):
            param_types = "".join(str(item) for item in values[7])
        args = list(values[6]) if len(values) > 6 and isinstance(values[6], list) else []
        return DubboRequest(
            version=strings[0],
            service=strings[1],
            service_version=strings[2],
            method=str(values[5]) if len(values) > 5 else "",
            param_types=param_types,
            args=args,
        )

    return DubboRequest(
        version=strings[0],
        service=strings[1],
        service_version=strings[2],
        method=strings[3],
        param_types=strings[4],
        args=list(values[5:]),
    )


def encode_request_body(
    service: str,
    method: str,
    args: list[Any] | None = None,
    *,
    param_types: str = "",
    version: str = "2.0.2",
    service_version: str = "0.0.0",
) -> bytes:
    """构造 Hessian2 请求体（用于自测与模拟请求）。"""
    buffer = bytearray()
    for value in (version, service, service_version, method, param_types):
        buffer.extend(encode(value))
    for value in (args or []):
        buffer.extend(encode(value))
    return bytes(buffer)


def _response_flag(data: bytes) -> int:
    """兼容 Hessian2 紧凑 int 标记与旧版裸标记。"""
    marker = data[0]
    if 0x90 <= marker <= 0x92:
        return marker - 0x90
    return marker


def encode_response_body(value: Any = None, exception: str | None = None) -> bytes:
    """构造响应体：正常值 / null / 异常。"""
    if exception is not None:
        return bytes([0x90 + RESPONSE_WITH_EXCEPTION]) + encode(exception)
    if value is None:
        return bytes([0x90 + RESPONSE_NULL_VALUE])
    return bytes([0x90 + RESPONSE_VALUE]) + encode(value)


def decode_response_body(data: bytes) -> Any:
    """解析响应体；异常以 RuntimeError 抛出。"""
    if not data:
        raise ValueError("空 Dubbo 响应体")
    flag = _response_flag(data)
    if flag == RESPONSE_NULL_VALUE:
        return None
    if flag == RESPONSE_WITH_EXCEPTION:
        values = decode_all(data[1:])
        raise RuntimeError(str(values[0]) if values else "Dubbo remote exception")
    if flag == RESPONSE_VALUE:
        values = decode_all(data[1:])
        return values[0] if values else None
    raise HessianError(f"未知 Dubbo 响应标记: 0x{data[0]:02x}")


def encode_response(
    request_id: int,
    body: bytes,
    *,
    status: int = STATUS_OK,
    event: bool = False,
) -> bytes:
    """生成完整 Dubbo 响应报文。"""
    return encode_header(
        request_id, len(body), request=False, event=event, status=status
    ) + body
