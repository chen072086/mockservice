"""MySQL 仿真引擎：mysql-mimic 适配层 + 自研协议 B 计划（MysqlBackend 接口隔离）。

主方案 mysql-mimic：异步、与 pymysql 兼容；若导入或启动失败，自动切换到自研
HandshakeV10 + mysql_native_password + COM_QUERY 协议层，切换成本为零配置。
"""
from __future__ import annotations

import asyncio
import json
import struct
import time
from abc import ABC, abstractmethod
from typing import Any

from app.core.action import ActionResult
from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import utc_now
from app.core.rule_store import RuleStore
from app.engines.base import BaseEngine
from app.engines.mysql_schema import QueryResult, SqlSchemaStore


class MysqlBackend(ABC):
    """MySQL 查询处理后端接口。"""

    @abstractmethod
    async def on_connect(self, session: Any) -> None:
        """连接建立。"""

    @abstractmethod
    async def on_query(self, session: Any, sql: str) -> QueryResult:
        """处理一条 SQL。"""


class SqlBackend(MysqlBackend):
    """把 SqlSchemaStore 适配到 MysqlBackend。"""

    def __init__(self, schema: SqlSchemaStore) -> None:
        self.schema = schema

    async def on_connect(self, session: Any) -> None:
        return None

    async def on_query(self, session: Any, sql: str) -> QueryResult:
        return await self.schema.execute(sql)


# --------------------------- 自研 MySQL 协议层（B 计划） ---------------------------

CLIENT_LONG_PASSWORD = 0x00000001
CLIENT_FOUND_ROWS = 0x00000002
CLIENT_LONG_FLAG = 0x00000004
CLIENT_CONNECT_WITH_DB = 0x00000008
CLIENT_PROTOCOL_41 = 0x00000200
CLIENT_TRANSACTIONS = 0x00002000
CLIENT_SECURE_CONNECTION = 0x00008000
CLIENT_PLUGIN_AUTH = 0x00080000
CLIENT_CONNECT_ATTRS = 0x00100000
SERVER_CAPABILITIES = (
    CLIENT_LONG_PASSWORD
    | CLIENT_FOUND_ROWS
    | CLIENT_LONG_FLAG
    | CLIENT_CONNECT_WITH_DB
    | CLIENT_PROTOCOL_41
    | CLIENT_TRANSACTIONS
    | CLIENT_SECURE_CONNECTION
    | CLIENT_PLUGIN_AUTH
)
MYSQL_TYPE_LONG = 3
MYSQL_TYPE_FLOAT = 5
MYSQL_TYPE_LONGLONG = 8
MYSQL_TYPE_DATETIME = 12
MYSQL_TYPE_VAR_STRING = 253
SERVER_STATUS_AUTOCOMMIT = 0x0002


def _lenenc_int(value: int) -> bytes:
    """MySQL 长度编码整数。"""
    if value < 0xFB:
        return bytes([value])
    if value < 0x10000:
        return b"\xfc" + struct.pack("<H", value)
    if value < 0x1000000:
        return b"\xfd" + value.to_bytes(3, "little")
    return b"\xfe" + struct.pack("<Q", value)


def _lenenc_str(value: Any) -> bytes:
    """MySQL 长度编码字符串。"""
    raw = str(value).encode("utf-8")
    return _lenenc_int(len(raw)) + raw


def _packet(payload: bytes, sequence: int) -> bytes:
    """封装 MySQL 包：3 字节长度 + 1 字节序号 + 载荷。"""
    return len(payload).to_bytes(3, "little") + bytes([sequence & 0xFF]) + payload


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """读取一个 MySQL 包，返回 (序号, 载荷)。"""
    header = await reader.readexactly(4)
    length = int.from_bytes(header[:3], "little")
    payload = await reader.readexactly(length) if length else b""
    return header[3], payload


def _ok_packet(affected_rows: int = 0, insert_id: int = 0) -> bytes:
    """构造 OK 包载荷。"""
    return (
        b"\x00"
        + _lenenc_int(max(0, affected_rows))
        + _lenenc_int(max(0, insert_id))
        + struct.pack("<HH", SERVER_STATUS_AUTOCOMMIT, 0)
    )


def _err_packet(message: str, code: int = 1064) -> bytes:
    """构造 ERR 包载荷。"""
    return b"\xff" + struct.pack("<H", code) + b"#HY000" + message.encode("utf-8")[:200]


def _eof_packet() -> bytes:
    """构造 EOF 包载荷。"""
    return b"\xfe" + struct.pack("<HH", 0, SERVER_STATUS_AUTOCOMMIT)


def _column_packet(name: str, value: Any = None) -> bytes:
    """构造列定义包载荷。"""
    if isinstance(value, bool):
        column_type = MYSQL_TYPE_LONG
    elif isinstance(value, int):
        column_type = MYSQL_TYPE_LONGLONG
    elif isinstance(value, float):
        column_type = MYSQL_TYPE_FLOAT
    else:
        column_type = MYSQL_TYPE_VAR_STRING
    return (
        _lenenc_str("def")
        + _lenenc_str("mockdb")
        + _lenenc_str("")
        + _lenenc_str("")
        + _lenenc_str(name)
        + _lenenc_str(name)
        + b"\x0c"
        + struct.pack("<H", 33)
        + struct.pack("<I", 1024)
        + bytes([column_type])
        + struct.pack("<H", 0)
        + b"\x00\x00\x00"
    )


def _row_packet(values: list[Any]) -> bytes:
    """构造结果行包载荷。"""
    parts: list[bytes] = []
    for value in values:
        if value is None:
            parts.append(b"\xfb")
        elif isinstance(value, bool):
            parts.append(str(int(value)).encode("utf-8"))
        else:
            parts.append(_lenenc_str(value))
    return b"".join(parts)


def _read_cstring(payload: bytes, pos: int) -> tuple[str, int]:
    """读取 NUL 结尾字符串。"""
    end = payload.find(b"\x00", pos)
    if end < 0:
        end = len(payload)
    return payload[pos:end].decode("utf-8", errors="replace"), end + 1


class _NativeMysqlProtocol:
    """自研最小 MySQL 服务端协议。"""

    def __init__(self, engine: "MysqlEngine") -> None:
        self.engine = engine

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """单个客户端连接：握手 → 命令循环。"""
        peer = writer.get_extra_info("peername")
        source = f"{peer[0]}:{peer[1]}" if peer else "unknown"
        auth = b"0123456789abcdefghij"
        greeting = (
            b"\x0a"
            + b"8.0.30-mock\x00"
            + struct.pack("<I", 1)
            + auth[:8]
            + b"\x00"
            + struct.pack("<H", SERVER_CAPABILITIES & 0xFFFF)
            + b"\x21"
            + struct.pack("<H", SERVER_STATUS_AUTOCOMMIT)
            + struct.pack("<H", SERVER_CAPABILITIES >> 16)
            + bytes([21])
            + b"\x00" * 10
            + auth[8:] 
            + b"\x00"
            + b"mysql_native_password\x00"
        )
        writer.write(_packet(greeting, 0))
        await writer.drain()
        try:
            seq, response = await _read_packet(reader)
            if response and response[0] == 0xFF:
                return
            # SSLRequest：本 Mock 不提供 TLS，直接拒绝
            capabilities = int.from_bytes(response[:4], "little") if len(response) >= 4 else 0
            if capabilities & 0x800:
                writer.write(_packet(_err_packet("TLS not supported by mock server", 1043), seq + 1))
                await writer.drain()
                return
            await self.engine.backend.on_connect(source)
            writer.write(_packet(_ok_packet(), seq + 1))
            await writer.drain()

            while True:
                try:
                    seq, payload = await _read_packet(reader)
                except asyncio.IncompleteReadError:
                    break
                if not payload:
                    continue
                command = payload[0]
                if command == 0x01:  # COM_QUIT
                    break
                if command == 0x0E:  # COM_PING
                    writer.write(_packet(_ok_packet(), seq + 1))
                    await writer.drain()
                    continue
                if command in (0x02, 0x1B, 0x01):  # INIT_DB / SET_OPTION
                    writer.write(_packet(_ok_packet(), seq + 1))
                    await writer.drain()
                    continue
                if command == 0x03:  # COM_QUERY
                    sql = payload[1:].decode("utf-8", errors="replace")
                    started = time.perf_counter()
                    result = await self.engine.backend.on_query(source, sql)
                    await self.engine.record_query(source, sql, result, started)
                    await self._send_result(writer, result, seq + 1)
                    continue
                if command == 0x16:  # COM_STMT_PREPARE
                    writer.write(
                        _packet(_err_packet("Prepared statements are not supported by mock", 1295), seq + 1)
                    )
                else:
                    writer.write(_packet(_ok_packet(), seq + 1))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            try:
                writer.write(_packet(_err_packet(f"Mock error: {exc}"), 1))
                await writer.drain()
            except Exception:
                pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _send_result(
        self, writer: asyncio.StreamWriter, result: QueryResult, sequence: int
    ) -> None:
        """把 QueryResult 编码为 MySQL 响应包。"""
        if result.error:
            writer.write(_packet(_err_packet(result.error, result.error_code), sequence))
            await writer.drain()
            return
        if not result.columns:
            writer.write(_packet(_ok_packet(result.affected_rows, result.insert_id), sequence))
            await writer.drain()
            return
        sequence = (sequence + 1) & 0xFF
        writer.write(_packet(_lenenc_int(len(result.columns)), 1))
        sequence = 2
        for index, name in enumerate(result.columns):
            sample = result.rows[0][index] if result.rows and index < len(result.rows[0]) else ""
            writer.write(_packet(_column_packet(name, sample), sequence))
            sequence = (sequence + 1) & 0xFF
        writer.write(_packet(_eof_packet(), sequence))
        sequence = (sequence + 1) & 0xFF
        for row in result.rows:
            writer.write(_packet(_row_packet(list(row)), sequence))
            sequence = (sequence + 1) & 0xFF
        writer.write(_packet(_eof_packet(), sequence))
        await writer.drain()


# --------------------------- 引擎 ---------------------------

class MysqlEngine(BaseEngine):
    """监听 3307 的 MySQL 协议仿真引擎。"""

    protocol = "sql"

    def __init__(self, store: RuleStore, logger: RequestLogger, config: Config) -> None:
        super().__init__(store, logger, config)
        self.port = config.port("sql")
        self.schema = SqlSchemaStore(store)
        self.backend: MysqlBackend = SqlBackend(self.schema)
        self.mode = "mysql-mimic"
        self._mimic_server: Any = None
        self._native_server: asyncio.AbstractServer | None = None

    async def run(self) -> None:
        self.running = True
        try:
            await self._run_mimic()
        except ImportError as exc:
            self.mode = "native"
            print(f"[sql] mysql-mimic 不可用({exc})，切换自研协议层")
            await self._run_native()
        except Exception as exc:
            self.mode = "native"
            print(f"[sql] mysql-mimic 启动失败({exc})，切换自研协议层")
            await self._run_native()
        finally:
            self.running = False

    async def stop(self) -> None:
        if self._mimic_server is not None:
            try:
                await self._mimic_server.close()
            except Exception:
                pass
        if self._native_server is not None:
            self._native_server.close()
            try:
                await self._native_server.wait_closed()
            except Exception:
                pass
        self.running = False

    async def _run_mimic(self) -> None:
        """主方案：mysql-mimic Session 适配。"""
        import mysql_mimic
        from mysql_mimic import MysqlServer, Session

        engine = self

        class MockSession(Session):  # type: ignore[misc]
            """mysql-mimic 会话：把 SQL 转交给统一后端。"""

            async def query(self, expression: Any, sql: str, attrs: dict[str, str]) -> Any:
                started = time.perf_counter()
                result = await engine.backend.on_query(self, sql)
                await engine.record_query(str(getattr(self, "username", "client")), sql, result, started)
                if result.error:
                    raise mysql_mimic.errors.MysqlError(  # type: ignore[attr-defined]
                        result.error, result.error_code
                    )
                if not result.columns:
                    return None
                return result.rows, result.columns

        self._mimic_server = MysqlServer(session_factory=MockSession)
        await self._mimic_server.start_server(host=self.host, port=self.port)
        print(f"[sql] mysql-mimic 协议层已就绪 :{self.port}")
        await self._mimic_server.serve_forever()

    async def _run_native(self) -> None:
        """B 计划：自研协议层。"""
        protocol = _NativeMysqlProtocol(self)
        self._native_server = await asyncio.start_server(
            protocol.handle, self.host, self.port
        )
        print(f"[sql] 自研 MySQL 协议层已就绪 :{self.port}")
        try:
            async with self._native_server:
                await self._native_server.serve_forever()
        finally:
            self.running = False

    async def record_query(
        self, source: str, sql: str, result: QueryResult, started: float
    ) -> None:
        """记录 SQL 请求日志并更新命中计数。"""
        rule = await self.schema.match_rule(sql)
        latency = int((time.perf_counter() - started) * 1000)
        summary = " ".join(str(sql).split())[:80]
        response_body = json.dumps(
            {"columns": result.columns, "rows": result.rows[:20], "affected_rows": result.affected_rows},
            ensure_ascii=False,
            default=str,
        )
        await self._log(
            ts=utc_now(),
            source=source,
            summary=summary,
            hit=rule is not None,
            rule_id=rule.id if rule else None,
            rule_name=rule.name if rule else None,
            latency_ms=latency,
            request={"sql": str(sql)[:5000], "protocol": self.mode},
            response={"body": response_body[:10000]},
        )
        if rule is not None:
            await self.store.incr_hit(rule.id)
