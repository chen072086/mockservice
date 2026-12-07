"""TCP 与 SOAP 引擎的原生客户端验收测试（阻塞客户端放到线程执行，避免卡住事件循环）。"""
from __future__ import annotations

import asyncio

import httpx
import pytest
import zeep

from app.engines.soap_engine import SoapEngine
from app.engines.tcp_engine import TcpEngine
from conftest import running_engine


@pytest.mark.asyncio
async def test_tcp_delimiter_text_reply(env) -> None:
    config, store, logger = env
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    await store.create_rule({
        "name": "TCP 文本应答",
        "protocol": "tcp",
        "enabled": True,
        "matchers": [{"type": "text_keyword", "params": {"keyword": "HELLO"}}],
        "action": {
            "type": "reply",
            "params": {
                "payload": "WORLD", "mode": "text", "frame_mode": "delimiter",
                "frame_delimiter": "0A", "delay_ms": 0,
            },
        },
    })
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"HELLO\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(4096), 2.0) == b"WORLD"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_tcp_length_prefix_hex_reply(env) -> None:
    config, store, logger = env
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    await store.create_rule({
        "name": "TCP HEX 应答",
        "protocol": "tcp",
        "enabled": True,
        "matchers": [{"type": "hex_prefix", "params": {"hex": "0103"}}],
        "action": {
            "type": "reply",
            "params": {
                "payload": "AABB", "mode": "hex", "frame_mode": "length",
                "frame_size_bytes": 2, "frame_byteorder": "big", "delay_ms": 0,
            },
        },
    })
    payload = b"\x01\x03\x00\x00\x00\x02"
    frame = len(payload).to_bytes(2, "big") + payload
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(frame)
        await writer.drain()
        assert await asyncio.wait_for(reader.read(4096), 2.0) == bytes.fromhex("AABB")
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_tcp_fixed_length_codec(env) -> None:
    config, store, logger = env
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    await store.create_rule({
        "name": "TCP 定长应答",
        "protocol": "tcp",
        "enabled": True,
        "matchers": [{"type": "text_keyword", "params": {"keyword": "PING"}}],
        "action": {
            "type": "reply",
            "params": {
                "payload": "PONG", "mode": "text", "frame_mode": "fixed",
                "frame_length": 4, "delay_ms": 0,
            },
        },
    })
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"PING")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(4096), 2.0) == b"PONG"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_soap_wsdl_and_zeep_call(env) -> None:
    config, store, logger = env
    engine = SoapEngine(store, logger, config)
    port = config.port("soap")
    namespace = "http://mock.local/soap/MockService"
    await store.create_rule({
        "name": "SOAP GetUser",
        "protocol": "soap",
        "enabled": True,
        "matchers": [
            {"type": "body_first_element", "params": {"value": "GetUser"}},
            {"type": "soap_action", "params": {"value": "GetUser"}},
        ],
        "action": {
            "type": "response",
            "params": {
                "xml_template": (
                    f'<ns:GetUserResponse xmlns:ns="{namespace}">'
                    '<ns:result>mock-user</ns:result></ns:GetUserResponse>'
                ),
                "status_code": 200,
                "delay_ms": 0,
            },
        },
    })
    async with running_engine(engine, port):
        wsdl_url = f"http://127.0.0.1:{port}/MockService?wsdl"

        def call_zeep() -> str:
            client = zeep.Client(wsdl=wsdl_url)
            return str(client.service.GetUser())

        result = await asyncio.wait_for(asyncio.to_thread(call_zeep), 20.0)
        assert result == "mock-user"


@pytest.mark.asyncio
async def test_soap_fault_on_no_match(env) -> None:
    config, store, logger = env
    engine = SoapEngine(store, logger, config)
    port = config.port("soap")
    envelope = (
        '<?xml version="1.0"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body><Unknown/></soap:Body></soap:Envelope>'
    )
    async with running_engine(engine, port):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"http://127.0.0.1:{port}/MockService",
                content=envelope.encode("utf-8"),
                headers={"Content-Type": "text/xml", "SOAPAction": "Unknown"},
            )
            assert response.status_code == 500
            assert "Fault" in response.text
