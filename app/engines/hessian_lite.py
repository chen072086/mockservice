"""自研 Hessian2 子集编解码器（无可靠 Py3 Hessian 库，故自研）。

支持类型：null / bool / int / long / double / date / string / bytes / list / map。
覆盖 Dubbo 直连仿真所需的全部 JSON 可表达类型。解码同时接受规范标记与压缩标记
（压缩 int/string/long/list/map），以便与 Java Hessian2 输出互认。
"""
from __future__ import annotations

import struct
from datetime import date, datetime, timezone
from typing import Any

TAG_NULL = 0x4E
TAG_TRUE = 0x54
TAG_FALSE = 0x46
TAG_INT = 0x49
TAG_LONG = 0x4C
TAG_DOUBLE = 0x44
TAG_DATE = 0x64
TAG_STRING = 0x53
TAG_CHUNK_STRING = 0x52
TAG_BINARY = 0x42
TAG_BINARY_FINAL = 0x62
TAG_LIST = 0x55
TAG_LIST_FIXED = 0x56
TAG_LIST_UNTYPED = 0x57
TAG_LIST_FIXED_UNTYPED = 0x58
TAG_MAP = 0x48
TAG_MAP_TYPED = 0x4D
TAG_REF = 0x51
TAG_END = 0x5A
TAG_OBJECT = 0x4F

INT_MIN = -(2**31)
INT_MAX = 2**31 - 1
LONG_MIN = -(2**63)
LONG_MAX = 2**63 - 1


class HessianError(ValueError):
    """Hessian 编解码错误。"""


class _Encoder:
    """Hessian2 编码器。"""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, value: Any) -> None:
        """把 Python 值编码追加到缓冲区。"""
        if value is None:
            self.buffer.append(TAG_NULL)
        elif isinstance(value, bool):
            self.buffer.append(TAG_TRUE if value else TAG_FALSE)
        elif isinstance(value, int):
            if INT_MIN <= value <= INT_MAX:
                self.buffer.append(TAG_INT)
                self.buffer.extend(struct.pack(">i", value))
            elif LONG_MIN <= value <= LONG_MAX:
                self.buffer.append(TAG_LONG)
                self.buffer.extend(struct.pack(">q", value))
            else:
                raise HessianError(f"整数超出 Hessian long 范围: {value}")
        elif isinstance(value, float):
            self.buffer.append(TAG_DOUBLE)
            self.buffer.extend(struct.pack(">d", value))
        elif isinstance(value, (datetime, date)):
            if not isinstance(value, datetime):
                value = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            millis = int(value.timestamp() * 1000)
            self.buffer.append(TAG_DATE)
            self.buffer.extend(struct.pack(">q", millis))
        elif isinstance(value, str):
            raw = value.encode("utf-8")
            size = len(raw)
            if size <= 0x1F:
                self.buffer.append(size)
                self.buffer.extend(raw)
            elif size <= 0x3FF:
                self.buffer.append(0x30 | (size >> 8))
                self.buffer.append(size & 0xFF)
                self.buffer.extend(raw)
            elif size <= 0xFFFF:
                self.buffer.append(TAG_STRING)
                self.buffer.extend(struct.pack(">H", size))
                self.buffer.extend(raw)
            else:
                offset = 0
                while size - offset > 0xFFFF:
                    chunk = raw[offset : offset + 0xFFFF]
                    offset += len(chunk)
                    self.buffer.append(TAG_CHUNK_STRING)
                    self.buffer.extend(struct.pack(">H", len(chunk)))
                    self.buffer.extend(chunk)
                chunk = raw[offset:]
                self.buffer.append(TAG_STRING)
                self.buffer.extend(struct.pack(">H", len(chunk)))
                self.buffer.extend(chunk)
        elif isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            size = len(raw)
            if size <= 0x0F:
                self.buffer.append(0x20 | size)
                self.buffer.extend(raw)
            elif size <= 0x3FF:
                self.buffer.append(0x34 | (size >> 8))
                self.buffer.append(size & 0xFF)
                self.buffer.extend(raw)
            elif size <= 0xFFFF:
                self.buffer.append(TAG_BINARY_FINAL)
                self.buffer.extend(struct.pack(">H", size))
                self.buffer.extend(raw)
            else:
                raise HessianError("单次 binary 编码不支持超过 65535 字节")
        elif isinstance(value, dict):
            # Hessian2 规范 map：类型串 + 键值对 + Z 结束标记
            self.buffer.append(TAG_MAP_TYPED)
            self.write("")
            for key, item in value.items():
                self.write(key)
                self.write(item)
            self.buffer.append(TAG_END)
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
            self.buffer.append(TAG_LIST)
            self.write("")
            for item in items:
                self.write(item)
            self.buffer.append(TAG_END)
        else:
            raise HessianError(f"不支持的 Hessian 类型: {type(value).__name__}")


class _Decoder:
    """Hessian2 解码器。"""

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data = bytes(data)
        self.pos = pos
        self.refs: list[Any] = []

    def _byte(self) -> int:
        if self.pos >= len(self.data):
            raise HessianError("Hessian 数据意外结束")
        value = self.data[self.pos]
        self.pos += 1
        return value

    def _take(self, size: int) -> bytes:
        if size < 0 or self.pos + size > len(self.data):
            raise HessianError("Hessian 数据长度不足")
        value = self.data[self.pos : self.pos + size]
        self.pos += size
        return value

    def _u16(self) -> int:
        return struct.unpack(">H", self._take(2))[0]

    def _i32(self) -> int:
        return struct.unpack(">i", self._take(4))[0]

    def _i64(self) -> int:
        return struct.unpack(">q", self._take(8))[0]

    def _utf8(self, size: int) -> str:
        return self._take(size).decode("utf-8", errors="replace")

    def read(self) -> Any:
        """读取一个值。"""
        return self._read_tag(self._byte())

    def _read_map(self, *, typed: bool = True) -> dict[Any, Any]:
        """读取 Hessian2 map（类型 map 先读类型串，直到 Z 结束）。"""
        if typed:
            self.read()  # 类型名，通常为空串
        result: dict[Any, Any] = {}
        while self.pos < len(self.data) and self.data[self.pos] != TAG_END:
            key = self.read()
            result[key] = self.read()
        if self.pos < len(self.data):
            self.pos += 1
        return result

    def _read_list(self, *, typed: bool = True, count: int | None = None) -> list[Any]:
        """读取 list；count=None 表示读到 Z 结束。"""
        if typed:
            self.read()  # 元素类型，通常为空串
        if count is None:
            result: list[Any] = []
            while self.pos < len(self.data) and self.data[self.pos] != TAG_END:
                result.append(self.read())
            if self.pos < len(self.data):
                self.pos += 1
        else:
            result = [self.read() for _ in range(count)]
        self.refs.append(result)
        return result

    def _read_tag(self, tag: int) -> Any:
        if tag == TAG_NULL:
            return None
        if tag == TAG_TRUE:
            return True
        if tag == TAG_FALSE:
            return False
        if tag == TAG_INT:
            return self._i32()
        if tag == TAG_LONG:
            return self._i64()
        if tag == TAG_DOUBLE:
            return struct.unpack(">d", self._take(8))[0]
        if tag in (TAG_DATE, 0x4A):
            return datetime.fromtimestamp(self._i64() / 1000.0, tz=timezone.utc)
        if tag == 0x4B:
            return datetime.fromtimestamp(self._i32() * 60.0, tz=timezone.utc)
        if tag == TAG_STRING:
            return self._utf8(self._u16())
        if tag == TAG_CHUNK_STRING:
            chunks: list[str] = []
            marker = tag
            while True:
                if marker == TAG_CHUNK_STRING or marker == TAG_STRING:
                    chunks.append(self._utf8(self._u16()))
                elif 0x00 <= marker <= 0x1F:
                    chunks.append(self._utf8(marker))
                elif 0x30 <= marker <= 0x33:
                    chunks.append(self._utf8(((marker & 0x03) << 8) | self._byte()))
                else:
                    raise HessianError(f"非法字符串块标记: 0x{marker:02x}")
                if marker == TAG_STRING or marker <= 0x33:
                    break
                marker = self._byte()
            return "".join(chunks)
        if tag in (TAG_BINARY, TAG_BINARY_FINAL):
            return self._take(self._u16())
        if tag == TAG_LIST:
            return self._read_list(typed=True)
        if tag == TAG_LIST_FIXED:
            return self._read_list(typed=True, count=self._i32())
        if tag == TAG_LIST_UNTYPED:
            return self._read_list(typed=False)
        if tag == TAG_LIST_FIXED_UNTYPED:
            return self._read_list(typed=False, count=self._i32())
        if 0x70 <= tag <= 0x77:
            return self._read_list(typed=True, count=tag & 0x07)
        if 0x78 <= tag <= 0x7F:
            return self._read_list(typed=False, count=tag & 0x07)
        if tag == TAG_MAP_TYPED:
            result_map = self._read_map(typed=True)
            self.refs.append(result_map)
            return result_map
        if tag == TAG_MAP:
            result_map = self._read_map(typed=False)
            self.refs.append(result_map)
            return result_map
        if tag == TAG_REF:
            index = self._i32()
            if 0 <= index < len(self.refs):
                return self.refs[index]
            raise HessianError(f"非法的 Hessian 引用: {index}")
        if tag == TAG_OBJECT:
            class_name = self.read()
            fields: dict[str, Any] = {"__class__": class_name}
            while self.pos < len(self.data) and self.data[self.pos] != TAG_END:
                name = self.read()
                fields[str(name)] = self.read()
            if self.pos < len(self.data):
                self.pos += 1
            self.refs.append(fields)
            return fields
        if tag == TAG_END:
            return None

        # Hessian2 压缩形式
        if 0x00 <= tag <= 0x1F:
            return self._utf8(tag)
        if 0x20 <= tag <= 0x2F:
            return self._take(tag & 0x0F)
        if 0x30 <= tag <= 0x33:
            return self._utf8(((tag & 0x03) << 8) | self._byte())
        if 0x34 <= tag <= 0x37:
            return self._take(((tag & 0x03) << 8) | self._byte())
        if 0x38 <= tag <= 0x3F:
            value = ((tag & 0x07) << 16) | self._u16()
            return value - 0x80000 if value > 0x3FFFF else value
        if tag == 0x67:
            return 0.0
        if tag == 0x68:
            return 1.0
        if tag == 0x69:
            return float(struct.unpack(">b", self._take(1))[0])
        if tag == 0x6A:
            return float(struct.unpack(">h", self._take(2))[0])
        if tag == 0x6B:
            return struct.unpack(">f", self._take(4))[0]
        if 0x80 <= tag <= 0xBF:
            return tag - 0x90
        if 0xC0 <= tag <= 0xCF:
            value = ((tag & 0x0F) << 8) | self._byte()
            return value - 0x1000 if value > 0x7FF else value
        if 0xD0 <= tag <= 0xD7:
            value = ((tag & 0x07) << 16) | self._u16()
            return value - 0x80000 if value > 0x3FFFF else value
        if 0xD8 <= tag <= 0xEF:
            return tag - 0xE0
        if 0xF0 <= tag <= 0xFF:
            value = ((tag & 0x0F) << 8) | self._byte()
            return value - 0x1000 if value > 0x7FF else value
        raise HessianError(f"不支持的 Hessian 标记: 0x{tag:02x}")


def encode(value: Any) -> bytes:
    """把 Python 值编码为 Hessian2 字节串。"""
    encoder = _Encoder()
    encoder.write(value)
    return bytes(encoder.buffer)


def decode(data: bytes, pos: int = 0) -> tuple[Any, int]:
    """从字节串 pos 处解码一个值，返回 (值, 新位置)。"""
    decoder = _Decoder(data, pos)
    value = decoder.read()
    return value, decoder.pos


def decode_all(data: bytes) -> list[Any]:
    """顺序解码全部值（Dubbo 请求体由多个连续值组成）。"""
    values: list[Any] = []
    pos = 0
    while pos < len(data):
        value, pos = decode(data, pos)
        values.append(value)
    return values


# 便于记忆的别名
dumps = encode
loads = decode_all
