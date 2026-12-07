"""TCP 引擎：原始字节收发 + 三种拆包器 + 文本/HEX 双模式匹配 + 会话状态(P1-06)。"""
from __future__ import annotations

import asyncio
import json
import time
from abc import ABC, abstractmethod
from typing import Any

from app.core.action import ActionResult
from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import MatchContext, Rule, utc_now
from app.core.rule_store import RuleStore
from app.core.template import render_template
from app.engines.base import BaseEngine


class FrameCodec(ABC):
    """帧拆包器接口。"""

    @abstractmethod
    def feed(self, data: bytes) -> tuple[list[bytes], bytes]:
        """返回 (完整帧列表, 剩余未解析字节)。"""

    async def async_feed(self, reader: asyncio.StreamReader) -> bytes | None:
        """从 StreamReader 读取并返回一帧；连接关闭返回 None。"""
        buffer = b""
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                return None
            buffer += chunk
            frames, buffer = self.feed(buffer)
            if frames:
                return frames[0]


class FixedLengthCodec(FrameCodec):
    """定长拆包。"""

    def __init__(self, length: int = 8) -> None:
        self.length = max(1, int(length))

    def feed(self, data: bytes) -> tuple[list[bytes], bytes]:
        frames: list[bytes] = []
        while len(data) >= self.length:
            frames.append(data[: self.length])
            data = data[self.length :]
        return frames, data


class DelimiterCodec(FrameCodec):
    """分隔符拆包。"""

    def __init__(self, delimiter: bytes = b"\n") -> None:
        self.delimiter = delimiter or b"\n"

    def feed(self, data: bytes) -> tuple[list[bytes], bytes]:
        frames: list[bytes] = []
        while True:
            index = data.find(self.delimiter)
            if index < 0:
                break
            frames.append(data[:index])
            data = data[index + len(self.delimiter) :]
        return frames, data


class LengthPrefixCodec(FrameCodec):
    """长度前缀拆包（大端/小端，1/2/4 字节）。"""

    def __init__(self, size_bytes: int = 2, byteorder: str = "big") -> None:
        self.size_bytes = max(1, min(int(size_bytes), 8))
        self.byteorder = "little" if str(byteorder).lower() == "little" else "big"

    def feed(self, data: bytes) -> tuple[list[bytes], bytes]:
        """循环拆出缓冲区中全部完整帧，避免同一次写入的多帧粘包滞留。"""
        frames: list[bytes] = []
        while len(data) >= self.size_bytes:
            length = int.from_bytes(data[: self.size_bytes], self.byteorder)
            total = self.size_bytes + length
            if len(data) < total:
                break
            frames.append(data[self.size_bytes : total])
            data = data[total:]
        return frames, data


class RawCodec(FrameCodec):
    """不拆包：每次 read 视为一帧。"""

    def feed(self, data: bytes) -> tuple[list[bytes], bytes]:
        return ([data], b"") if data else ([], b"")


class TcpEngine(BaseEngine):
    """asyncio.start_server 实现的 TCP Mock 服务。"""

    protocol = "tcp"

    def __init__(self, store: RuleStore, logger: RequestLogger, config: Config) -> None:
        super().__init__(store, logger, config)
        self.port = config.port("tcp")
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[asyncio.StreamWriter] = set()

    async def run(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_conn, self.host, self.port
        )
        self.running = True
        try:
            async with self._server:
                await self._server.serve_forever()
        finally:
            self.running = False

    async def stop(self) -> None:
        for writer in list(self._connections):
            try:
                writer.close()
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=3)
            except Exception:
                pass
        self.running = False

    @staticmethod
    def _decode_hex(value: str) -> bytes:
        """解析 HEX 字符串，失败时返回 UTF-8 字节。"""
        cleaned = "".join(ch for ch in str(value) if not ch.isspace())
        try:
            return bytes.fromhex(cleaned)
        except ValueError:
            return str(value).encode("utf-8")

    @classmethod
    def _pick_codec(cls, rule: Rule | None) -> FrameCodec:
        """按命中规则的 action 参数选择拆包器。"""
        params = rule.action.params if rule else {}
        mode = str(params.get("frame_mode", "delimiter") or "delimiter")
        if mode == "fixed":
            return FixedLengthCodec(int(params.get("frame_length", 8) or 8))
        if mode == "length":
            return LengthPrefixCodec(
                int(params.get("frame_size_bytes", 2) or 2),
                str(params.get("frame_byteorder", "big")),
            )
        if mode == "raw":
            return RawCodec()
        return DelimiterCodec(cls._decode_hex(params.get("frame_delimiter", "0A") or "0A"))

    def _context(self, frame: bytes, source: str, session: dict[str, Any]) -> MatchContext:
        """构造 TCP 帧上下文。"""
        return MatchContext(
            protocol="tcp",
            request_meta={
                "path": "/",
                "method": "TCP",
                "source": source,
                "client": source,
                "headers": {},
            },
            raw_payload=frame,
            variables={"session": session},
        )

    def _select_rule(self, ctx: MatchContext) -> Rule | None:
        for rule in self.rules():
            if all(matcher.match(ctx) for matcher in rule.matchers):
                return rule
        return None

    async def _handle_frame(
        self,
        frame: bytes,
        ctx: MatchContext,
        writer: asyncio.StreamWriter,
    ) -> tuple[bool, str]:
        """处理单帧，返回 (是否命中, 应答摘要)。"""
        started = time.perf_counter()
        rule = self._select_rule(ctx)
        reply_summary = ""
        hit = rule is not None
        try:
            if rule is None:
                response = ActionResult(
                    kind="response",
                    status_code=404,
                    headers={},
                    body=json.dumps({"code": 404, "message": "No mock rule matched"}, ensure_ascii=False),
                )
            else:
                ctx.variables["__call_index"] = rule.hit_count + 1
                response = await rule.action.execute(ctx)

            if response.kind == "disconnect":
                writer.close()
                reply_summary = "<disconnect>"
            elif response.kind == "timeout":
                await asyncio.sleep(min(float(response.params.get("timeout_ms", 15000)) / 1000, 60))
                reply_summary = "<timeout>"
            elif response.kind == "reply":
                payload = str(response.payload or "")
                mode = str(response.params.get("mode", "text"))
                data = self._decode_hex(payload) if mode == "hex" else render_template(payload, ctx).encode("utf-8")
                writer.write(data)
                await writer.drain()
                reply_summary = data[:200].hex() if mode == "hex" else data.decode("utf-8", errors="replace")[:200]
            else:
                body = render_template(response.body, ctx)
                writer.write(body.encode("utf-8"))
                await writer.drain()
                reply_summary = body[:200]
        except Exception as exc:
            reply_summary = f"<error: {exc}>"
            try:
                writer.write(f"mock error: {exc}\n".encode("utf-8"))
                await writer.drain()
            except Exception:
                pass

        latency = int((time.perf_counter() - started) * 1000)
        await self._log(
            ts=utc_now(),
            source=ctx.meta("source", ""),
            summary=ctx.text[:120],
            hit=hit,
            rule_id=rule.id if rule else None,
            rule_name=rule.name if rule else None,
            latency_ms=latency,
            request={"frame_hex": frame[:2000].hex(), "text": ctx.text[:2000]},
            response={"summary": reply_summary},
        )
        if rule is not None:
            await self.store.incr_hit(rule.id)
        return hit, reply_summary

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """单个 TCP 连接的收发循环。"""
        peer = writer.get_extra_info("peername")
        source = f"{peer[0]}:{peer[1]}" if peer else "unknown"
        session: dict[str, Any] = {}
        self._connections.add(writer)
        # 规则热更新：每个连接初次取 codec；后续每次帧处理都重新读规则快照
        codec = self._pick_codec(self.rules()[0] if self.rules() else None)
        buffer = b""
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buffer += chunk
                frames, buffer = codec.feed(buffer)
                for frame in frames:
                    ctx = self._context(frame, source, session)
                    # P1-06：会话上下文可用于首包认证类交互
                    session["last_frame_hex"] = frame.hex()
                    session["frame_count"] = int(session.get("frame_count", 0)) + 1
                    hit, _ = await self._handle_frame(frame, ctx, writer)
                    if not hit and not frames:
                        break
                if writer.is_closing():
                    break
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            await self._log(
                source=source,
                summary=f"TCP connection error: {exc}",
                hit=False,
                latency_ms=0,
                request={"event": "error"},
                response={},
            )
        finally:
            self._connections.discard(writer)
            try:
                writer.close()
            except Exception:
                pass
