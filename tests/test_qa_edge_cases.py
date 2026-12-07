"""QA 独立边界/异常路径验证（严过关，fresh eyes）。

覆盖 PRD P0 需求的异常分支：HTTP 未命中/JSONPath/模板/延迟/场景序列，
TCP 三种拆包的分片与粘包、HEX 非法输入，SOAP 路由优先级与 Fault，
WebSocket 畸形消息与并发，MySQL 错误 SQL/未知表/认证，Web API 参数校验/导入/分页。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest
import websockets
import yaml

from app.api.app import create_app
from app.api.rules_api import router as _rules_router  # noqa: F401  确保路由已注册
from app.engines.http_engine import HttpEngine
from app.engines.mysql_schema import SqlSchemaStore
from app.engines.soap_engine import SoapEngine
from app.engines.tcp_engine import TcpEngine
from app.engines.ws_engine import WsEngine
from conftest import running_engine

# ---------------------------------------------------------------- 工具函数


def http_rule(
    name: str,
    matchers: list[dict[str, Any]],
    params: dict[str, Any],
    priority: int = 100,
) -> dict[str, Any]:
    return {
        "protocol": "http",
        "name": name,
        "priority": priority,
        "enabled": True,
        "matchers": matchers,
        "action": {"type": "response", "params": params},
    }


def tcp_rule(matchers: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocol": "tcp",
        "name": "QA TCP",
        "matchers": matchers,
        "action": {"type": "reply", "params": params},
    }


def soap_envelope(first_element: str = "Ping", *, ns12: bool = False) -> str:
    ns = (
        "http://www.w3.org/2003/05/soap-envelope"
        if ns12
        else "http://schemas.xmlsoap.org/soap/envelope/"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<soap:Envelope xmlns:soap="{ns}"><soap:Body>'
        f"<{first_element}/></soap:Body></soap:Envelope>"
    )


# ================================================================ HTTP


@pytest.mark.asyncio
async def test_qa_http_unmatched_returns_404_json(env) -> None:
    """未命中任何规则时返回 404 + JSON 说明，并记录未命中日志。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    await store.create_rule(http_rule(
        "only-post", [{"type": "path", "params": {"pattern": "/api/known"}}],
        {"status_code": 200, "body_template": "ok"},
    ))
    async with running_engine(engine):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"http://127.0.0.1:{config.port('http')}/api/unknown")
    assert response.status_code == 404
    assert response.json()["code"] == 404
    assert "No mock rule matched" in response.text
    rows = await logger.query(only_missed=True)
    assert len(rows) == 1 and rows[0]["hit"] is False


@pytest.mark.asyncio
async def test_qa_http_wrong_jsonpath_does_not_500(env) -> None:
    """错误/不存在的 JSONPath 应视为不匹配，不应导致 500 或进程异常。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    for index, path in enumerate(("$.not.exist", "$.a[", "$....", "$.items[99].id")):
        await store.create_rule(http_rule(
            f"bad-jsonpath-{index}",
            [{"type": "body_json", "params": {"path": path, "op": "eq", "value": "x"}}],
            {"status_code": 200, "body_template": "SHOULD_NOT_MATCH"},
        ))
    async with running_engine(engine):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"http://127.0.0.1:{config.port('http')}/api/x", json={"a": 1}
            )
    assert response.status_code == 404
    assert "SHOULD_NOT_MATCH" not in response.text


@pytest.mark.asyncio
async def test_qa_http_missing_template_variable_is_graceful(env) -> None:
    """模板引用不存在的变量时应渲染为空，而不是 500 或泄漏模板源码错误。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    await store.create_rule(http_rule(
        "template-missing",
        [{"type": "path", "params": {"pattern": "/tpl"}}],
        {"status_code": 200,
         "body_template": '{"uid":"{{ request.path_params.uid }}","extra":"{{ request.query.nope }}"}'},
    ))
    async with running_engine(engine):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"http://127.0.0.1:{config.port('http')}/tpl")
    assert response.status_code == 200
    body = response.json()
    assert body["uid"] == "" and body["extra"] == ""


@pytest.mark.asyncio
async def test_qa_http_fixed_delay_injection(env) -> None:
    """固定延迟注入应真实产生可观测耗时。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    await store.create_rule(http_rule(
        "delay", [{"type": "path", "params": {"pattern": "/slow"}}],
        {"status_code": 200, "body_template": "slow", "delay_ms": 200},
    ))
    async with running_engine(engine):
        started = time.perf_counter()
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"http://127.0.0.1:{config.port('http')}/slow")
        elapsed_ms = (time.perf_counter() - started) * 1000
    assert response.status_code == 200
    assert elapsed_ms >= 150, f"期望 >=150ms 延迟，实际 {elapsed_ms:.0f}ms"


@pytest.mark.asyncio
async def test_qa_http_fault_5xx_overrides_status_code(env) -> None:
    """5xx 故障注入即使规则配置了 200 也应返回 5xx。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    await store.create_rule(http_rule(
        "fault-5xx", [{"type": "path", "params": {"pattern": "/boom"}}],
        {"status_code": 200, "fault": "5xx", "body_template": "ignored"},
    ))
    async with running_engine(engine):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"http://127.0.0.1:{config.port('http')}/boom")
    assert 500 <= response.status_code <= 599
    assert "injected 5xx fault" in response.text


@pytest.mark.asyncio
async def test_qa_http_sequence_exhaustion_repeats_last_scenario(env) -> None:
    """P1-04：按调用次数返回不同响应；次数用尽后重复最后一个场景。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    await store.create_rule(http_rule(
        "seq", [{"type": "path", "params": {"pattern": "/seq"}}],
        {"status_code": 200, "body_template": "default",
         "sequence": [
             {"index": 1, "body_template": "one"},
             {"index": 2, "body_template": "two", "status_code": 201},
         ]},
    ))
    async with running_engine(engine):
        async with httpx.AsyncClient(timeout=5) as client:
            url = f"http://127.0.0.1:{config.port('http')}/seq"
            results = [await client.get(url) for _ in range(3)]
    assert results[0].text == "one" and results[0].status_code == 200
    assert results[1].text == "two" and results[1].status_code == 201
    assert results[2].text == "two" and results[2].status_code == 201


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def test_qa_http_all_methods_supported(env, method: str) -> None:
    """P0-07：七种 HTTP 方法均可被 catch-all 路由接管。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    await store.create_rule(http_rule("all-methods", [
        {"type": "path", "params": {"pattern": "/method"}},
        {"type": "method", "params": {"methods": [method]}},
    ], {"status_code": 202, "body_template": "ok"}))
    async with running_engine(engine):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.request(
                method, f"http://127.0.0.1:{config.port('http')}/method"
            )
    assert response.status_code == 202


# ================================================================ TCP


@pytest.mark.asyncio
async def test_qa_tcp_fixed_fragmented_then_two_frames_in_one_write(env) -> None:
    """定长拆包：分片发送可拼帧，一次写入多帧应全部处理。"""
    config, store, logger = env
    await store.create_rule(tcp_rule(
        [{"type": "text_keyword", "params": {"keyword": "PING"}}],
        {"payload": "PONG", "mode": "text", "frame_mode": "fixed", "frame_length": 4},
    ))
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"PI")
        await writer.drain()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.read(4), 0.2)
        writer.write(b"NG")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(4), 2.0) == b"PONG"
        writer.write(b"PINGPING")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(8), 2.0) == b"PONGPONG"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_qa_tcp_delimiter_fragmented_and_piggyback(env) -> None:
    """分隔符拆包：半个报文不提前应答；一次写入两条应收到两条应答。"""
    config, store, logger = env
    await store.create_rule(tcp_rule(
        [{"type": "text_keyword", "params": {"keyword": "HELLO"}}],
        {"payload": "WORLD", "mode": "text", "frame_mode": "delimiter", "frame_delimiter": "0A"},
    ))
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"HEL")
        await writer.drain()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.read(5), 0.2)
        writer.write(b"LO\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(5), 2.0) == b"WORLD"
        writer.write(b"HELLO\nHELLO\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(10), 2.0) == b"WORLDWORLD"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_qa_tcp_length_prefix_fragmented(env) -> None:
    """长度前缀拆包：长度头与载荷分两次到达应正确拼帧。"""
    config, store, logger = env
    await store.create_rule(tcp_rule(
        [{"type": "text_keyword", "params": {"keyword": "HELLO"}}],
        {"payload": "OK", "mode": "text", "frame_mode": "length",
         "frame_size_bytes": 2, "frame_byteorder": "big"},
    ))
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write((5).to_bytes(2, "big"))
        await writer.drain()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.read(2), 0.2)
        writer.write(b"HELLO")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(2), 2.0) == b"OK"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_qa_tcp_length_prefix_two_frames_in_one_write(env) -> None:
    """长度前缀粘包：一次写入两帧应收到两条应答（PRD P0-13 拆包正确性）。"""
    config, store, logger = env
    await store.create_rule(tcp_rule(
        [{"type": "text_keyword", "params": {"keyword": "HELLO"}}],
        {"payload": "OK", "mode": "text", "frame_mode": "length",
         "frame_size_bytes": 2, "frame_byteorder": "big"},
    ))
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    frame = (5).to_bytes(2, "big") + b"HELLO"
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(frame + frame)
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(4), 2.0) == b"OKOK"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_qa_tcp_little_endian_length_prefix(env) -> None:
    """长度前缀支持小端字节序。"""
    config, store, logger = env
    await store.create_rule(tcp_rule(
        [{"type": "text_keyword", "params": {"keyword": "HI"}}],
        {"payload": "ACK", "mode": "text", "frame_mode": "length",
         "frame_size_bytes": 2, "frame_byteorder": "little"},
    ))
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write((2).to_bytes(2, "little") + b"HI")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(3), 2.0) == b"ACK"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_qa_tcp_invalid_hex_payload_does_not_crash(env) -> None:
    """HEX 模式配置非法应答值时不得崩溃，连接仍可用。"""
    config, store, logger = env
    await store.create_rule(tcp_rule(
        [{"type": "text_keyword", "params": {"keyword": "PING"}}],
        {"payload": "ZZZZ", "mode": "hex", "frame_mode": "delimiter", "frame_delimiter": "0A"},
    ))
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"PING\n")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(64), 2.0)
        assert data, "非法 HEX 输入导致无应答"
        writer.write(b"PING\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(64), 2.0), "非法 HEX 后连接不可用"
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_qa_tcp_invalid_hex_matcher_is_unmatched(env) -> None:
    """HEX 前缀匹配器配置了非法十六进制时视为不匹配，返回未命中提示。"""
    config, store, logger = env
    await store.create_rule(tcp_rule(
        [{"type": "hex_prefix", "params": {"hex": "GG-NOT-HEX"}}],
        {"payload": "SHOULD_NOT_MATCH", "mode": "text"},
    ))
    engine = TcpEngine(store, logger, config)
    port = config.port("tcp")
    async with running_engine(engine, port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"\x01\x02\n")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(256), 2.0)
    assert b"SHOULD_NOT_MATCH" not in data
    assert b"404" in data


# ================================================================ SOAP


@pytest.mark.asyncio
async def test_qa_soap_action_takes_priority_over_body_element(env) -> None:
    """架构约定：SOAPAction 存在时优先按其路由，Body 首元素仅作为降级路由。"""
    config, store, logger = env
    engine = SoapEngine(store, logger, config)
    await store.create_rule({
        "protocol": "soap", "name": "body-route-low-priority-number", "priority": 10,
        "matchers": [{"type": "body_first_element", "params": {"value": "GetUser"}}],
        "action": {"type": "response", "params": {"xml_template": "<R>BODY</R>"}},
    })
    await store.create_rule({
        "protocol": "soap", "name": "action-route", "priority": 50,
        "matchers": [{"type": "soap_action", "params": {"value": "urn:ByAction"}}],
        "action": {"type": "response", "params": {"xml_template": "<R>ACTION</R>"}},
    })
    port = config.port("soap")
    async with running_engine(engine, port):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"http://127.0.0.1:{port}/MockService",
                content=soap_envelope("GetUser").encode("utf-8"),
                headers={"SOAPAction": "urn:ByAction", "Content-Type": "text/xml"},
            )
    assert response.status_code == 200
    assert "ACTION" in response.text, "SOAPAction 未优先于 Body 首元素"


@pytest.mark.asyncio
async def test_qa_soap_malformed_xml_returns_fault(env) -> None:
    """畸形 XML 必须返回结构正确的 SOAP 1.1 Fault 并带解析错误说明。"""
    config, store, logger = env
    engine = SoapEngine(store, logger, config)
    port = config.port("soap")
    async with running_engine(engine, port):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"http://127.0.0.1:{port}/MockService",
                content=b"<soap:Envelope><soap:Body><Broken>",
                headers={"Content-Type": "text/xml", "SOAPAction": "Broken"},
            )
    assert response.status_code == 500
    assert "Fault" in response.text and "faultstring" in response.text
    assert "XML" in response.text


@pytest.mark.asyncio
async def test_qa_soap_12_no_match_returns_12_fault(env) -> None:
    """SOAP 1.2 未命中应返回 SOAP 1.2 Fault 结构。"""
    config, store, logger = env
    engine = SoapEngine(store, logger, config)
    port = config.port("soap")
    async with running_engine(engine, port):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"http://127.0.0.1:{port}/MockService",
                content=soap_envelope("Unknown", ns12=True).encode("utf-8"),
                headers={"Content-Type": "application/soap+xml", "SOAPAction": "Unknown"},
            )
    assert response.status_code == 500
    assert "http://www.w3.org/2003/05/soap-envelope" in response.text
    assert "soap:Sender" in response.text


@pytest.mark.asyncio
async def test_qa_soap_malformed_xml_with_catch_all_rule_still_faults(env) -> None:
    """即使存在“匹配全部请求”的规则，畸形 XML 也应优先返回 Fault。"""
    config, store, logger = env
    engine = SoapEngine(store, logger, config)
    await store.create_rule({
        "protocol": "soap", "name": "catch-all",
        "matchers": [],
        "action": {"type": "response", "params": {"xml_template": "<R>OK</R>"}},
    })
    port = config.port("soap")
    async with running_engine(engine, port):
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.post(
                f"http://127.0.0.1:{port}/MockService",
                content=b"not xml at all <<<",
                headers={"Content-Type": "text/xml"},
            )
    assert response.status_code == 500
    assert "Fault" in response.text, "畸形 XML 被兜底规则吞掉，未返回 Fault"


# ================================================================ WebSocket


@pytest.mark.asyncio
async def test_qa_ws_malformed_messages_keep_connection_alive(env) -> None:
    """畸形消息（非法 UTF-8 二进制、空串、非 JSON）应得到 404 回复且连接不断开。"""
    config, store, logger = env
    await store.create_rule({
        "protocol": "ws", "name": "ping",
        "matchers": [{"type": "message_keyword", "params": {"keyword": "ping"}}],
        "action": {"type": "reply", "params": {"payload": "pong"}},
    })
    engine = WsEngine(store, logger, config)
    port = config.port("ws")
    async with running_engine(engine, port):
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            for message in (b"\xff\xfe\x00", "", "this-is-not-json"):
                await ws.send(message)
                reply = await asyncio.wait_for(ws.recv(), 2.0)
                assert "404" in reply
            await ws.send("ping")
            assert await asyncio.wait_for(ws.recv(), 2.0) == "pong"


@pytest.mark.asyncio
async def test_qa_ws_concurrent_connections(env) -> None:
    """多连接并发时消息匹配与回复互不串扰。"""
    config, store, logger = env
    await store.create_rule({
        "protocol": "ws", "name": "echo-name",
        "matchers": [{"type": "message_keyword", "params": {"keyword": "hello"}}],
        "action": {"type": "reply", "params": {"payload": "hi-{{ request.message }}"}},
    })
    engine = WsEngine(store, logger, config)
    port = config.port("ws")

    async def client(index: int) -> str:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(f"hello-{index}")
            return str(await asyncio.wait_for(ws.recv(), 3.0))

    async with running_engine(engine, port):
        replies = await asyncio.wait_for(
            asyncio.gather(*(client(i) for i in range(10))), 10.0
        )
    assert replies == [f"hi-hello-{i}" for i in range(10)]


@pytest.mark.asyncio
async def test_qa_ws_timed_push(env) -> None:
    """P0-12：定时推送动作按间隔主动发送消息。"""
    config, store, logger = env
    await store.create_rule({
        "protocol": "ws", "name": "push",
        "matchers": [],
        "action": {"type": "push", "params": {"payload": "tick", "interval_ms": 100}},
    })
    engine = WsEngine(store, logger, config)
    port = config.port("ws")
    async with running_engine(engine, port):
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            first = await asyncio.wait_for(ws.recv(), 2.0)
            second = await asyncio.wait_for(ws.recv(), 2.0)
    assert first == "tick" and second == "tick"


# ================================================================ MySQL（语句层 + 协议层）


@pytest.mark.asyncio
async def test_qa_sql_wrong_syntax_returns_error(env) -> None:
    """错误 SQL 应返回 MySQL 错误，而不是静默 OK。"""
    config, store, logger = env
    await store.create_rule({
        "protocol": "sql", "name": "user table",
        "matchers": [],
        "action": {"type": "sql_result", "params": {
            "table": "user", "columns": '["id","name"]',
            "rows": '[{"id":1,"name":"a"}]', "affected_rows": 0}},
    })
    schema = SqlSchemaStore(store)
    result = await schema.execute("SELCT * FROM user")
    assert result.error, "错误 SQL 应返回错误结果"


@pytest.mark.asyncio
async def test_qa_sql_unknown_table_returns_error(env) -> None:
    """未预设的未知表 SELECT 应报错（与 DESCRIBE 未知表行为一致）。"""
    config, store, logger = env
    await store.create_rule({
        "protocol": "sql", "name": "user table",
        "matchers": [],
        "action": {"type": "sql_result", "params": {
            "table": "user", "columns": '["id"]', "rows": '[{"id":1}]', "affected_rows": 0}},
    })
    schema = SqlSchemaStore(store)
    result = await schema.execute("SELECT * FROM no_such_table")
    assert result.error, "未知表应返回错误结果"


@pytest.mark.asyncio
async def test_qa_sql_transaction_and_variable_statements_ok(env) -> None:
    """P1-05：事务语句与常见管理语句不应报错。"""
    config, store, logger = env
    schema = SqlSchemaStore(store)
    for sql in ("BEGIN", "COMMIT", "ROLLBACK", "SET AUTOCOMMIT=1", "USE mockdb"):
        result = await schema.execute(sql)
        assert result.error is None, f"{sql} 不应报错: {result.error}"


@pytest.mark.asyncio
async def test_qa_sql_crud_boundaries(env) -> None:
    """SELECT WHERE/COUNT/ORDER/LIMIT 与 CRUD 影响行数边界。"""
    config, store, logger = env
    await store.create_rule({
        "protocol": "sql", "name": "user table",
        "matchers": [],
        "action": {"type": "sql_result", "params": {
            "table": "user", "columns": '["id","name"]',
            "rows": '[{"id":1,"name":"a"},{"id":2,"name":"b"}]', "affected_rows": 0}},
    })
    schema = SqlSchemaStore(store)
    assert (await schema.execute("SELECT COUNT(*) FROM user")).rows == [[2]]
    assert len((await schema.execute("SELECT * FROM user WHERE id = 2")).rows) == 1
    assert (await schema.execute("INSERT INTO user (id,name) VALUES (3,'c')")).affected_rows == 1
    assert (await schema.execute("UPDATE user SET name='z' WHERE id=1")).affected_rows == 1
    assert (await schema.execute("DELETE FROM user WHERE id=2")).affected_rows == 1
    assert (await schema.execute("SELECT * FROM user LIMIT 1")).rows != []


# ================================================================ Dubbo（P0-17/18 独立核对）


def test_qa_dubbo_header_and_body_roundtrip() -> None:
    """Dubbo 16 字节头与 Hessian2 请求/响应体编解码往返。"""
    from app.engines.dubbo_protocol import (
        HEADER_SIZE, MAGIC, decode_header, decode_request_body, decode_response_body,
        encode_header, encode_request_body, encode_response_body,
    )

    body = encode_request_body("com.example.UserService", "getUser", [42],
                               param_types="Ljava/lang/Long;")
    header = encode_header(987654321, len(body), request=True)
    assert len(header) == HEADER_SIZE
    parsed = decode_header(header)
    assert parsed.magic == MAGIC and parsed.is_request and parsed.is_twoway
    assert parsed.request_id == 987654321 and parsed.body_length == len(body)
    request = decode_request_body(body)
    assert request.service == "com.example.UserService"
    assert request.method == "getUser" and request.args == [42]
    response = encode_response_body({"name": "mock", "age": 18})
    assert decode_response_body(response) == {"name": "mock", "age": 18}


def test_qa_dubbo_invalid_header_rejected() -> None:
    """非法魔数/截断头必须明确报错，不能静默解析。"""
    import struct

    from app.engines.dubbo_protocol import decode_header

    with pytest.raises(ValueError):
        decode_header(b"\x00" * 4)
    with pytest.raises(ValueError):
        decode_header(struct.pack(">HBBQI", 0x0000, 0xC2, 20, 1, 0))


# ================================================================ Web API


def api_client(env) -> httpx.AsyncClient:
    config, store, logger = env
    app = create_app(store, logger, config)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://admin.test"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("protocol", "ftp"),
    ("name", ""),
    ("enabled", "not-bool"),
])
async def test_qa_api_rule_validation_rejected(env, field: str, value: Any) -> None:
    """规则 CRUD 参数校验：非法字段应返回业务错误码且不入库。"""
    config, store, logger = env
    rule = http_rule("valid", [], {"status_code": 200})
    rule[field] = value
    async with api_client(env) as client:
        response = await client.post("/api/rules", json=rule)
    assert response.json()["code"] != 0
    assert store.list_rules("http") == []


@pytest.mark.asyncio
async def test_qa_api_rule_invalid_matcher_and_action_type(env) -> None:
    """非法 matcher/action 类型应返回带字段路径的错误信息。"""
    config, store, logger = env
    rule = http_rule("valid", [{"type": "nope", "params": {}}], {"status_code": 200})
    async with api_client(env) as client:
        bad_matcher = await client.post("/api/rules", json=rule)
        rule["matchers"] = []
        rule["action"]["type"] = "nope"
        bad_action = await client.post("/api/rules", json=rule)
    assert "matchers[0].type" in bad_matcher.json()["message"]
    assert "action.type" in bad_action.json()["message"]


@pytest.mark.asyncio
async def test_qa_api_rule_crud_and_hot_update(env) -> None:
    """规则 CRUD 全链路 + 快照热更新（无需重启）。"""
    config, store, logger = env
    engine = HttpEngine(store, logger, config)
    async with running_engine(engine):
        async with api_client(env) as client:
            created = await client.post("/api/rules", json=http_rule(
                "qa-hot", [{"type": "path", "params": {"pattern": "/hot"}}],
                {"status_code": 200, "body_template": "v1"}))
            assert created.json()["code"] == 0
            rule_id = created.json()["data"]["id"]
            async with httpx.AsyncClient(timeout=5) as mock_client:
                url = f"http://127.0.0.1:{config.port('http')}/hot"
                assert (await mock_client.get(url)).text == "v1"
                await client.put(f"/api/rules/{rule_id}", json={
                    "action": {"type": "response", "params": {
                        "status_code": 200, "body_template": "v2"}}})
                assert (await mock_client.get(url)).text == "v2"
                await client.post(f"/api/rules/{rule_id}/toggle", json={"enabled": False})
                assert (await mock_client.get(url)).status_code == 404
                await client.delete(f"/api/rules/{rule_id}")
                assert store.list_rules("http") == []


@pytest.mark.asyncio
async def test_qa_api_yaml_import_invalid_reports_line(env) -> None:
    """YAML 语法错误应报告行号，且不写入任何规则。"""
    config, store, logger = env
    bad_yaml = "rules:\n  - protocol: http\n    name: [broken\n"
    async with api_client(env) as client:
        response = await client.post("/api/yaml/import", json={"yaml": bad_yaml})
    body = response.json()
    assert body["data"]["created"] == 0
    assert any("行" in error for error in body["data"]["errors"])
    assert store.list_rules() == []


@pytest.mark.asyncio
async def test_qa_api_yaml_import_is_atomic(env) -> None:
    """合法+非法规则混合导入时，合法规则也不应被部分写入。"""
    config, store, logger = env
    good = http_rule("good", [], {"status_code": 200})
    bad = dict(http_rule("bad", [{"type": "unknown", "params": {}}], {"status_code": 200}))
    text = yaml.safe_dump({"version": 1, "rules": [good, bad]}, allow_unicode=True)
    async with api_client(env) as client:
        response = await client.post("/api/yaml/import", json={"yaml": text})
    data = response.json()["data"]
    assert data["created"] == 0 and len(data["errors"]) == 1
    assert store.list_rules() == []


@pytest.mark.asyncio
async def test_qa_api_yaml_export_filters(env) -> None:
    """YAML 导出支持按协议与标签筛选。"""
    config, store, logger = env
    rule_a = http_rule("a", [], {"status_code": 200})
    rule_a["tags"] = ["keep"]
    rule_b = http_rule("b", [], {"status_code": 200})
    rule_b["tags"] = ["drop"]
    await store.create_rule(rule_a)
    await store.create_rule(rule_b)
    async with api_client(env) as client:
        by_tag = await client.get("/api/yaml/export", params={"tags": "keep"})
        by_protocol = await client.get("/api/yaml/export", params={"protocol": "ws"})
    assert [r["name"] for r in yaml.safe_load(by_tag.json()["data"]["yaml"])["rules"]] == ["a"]
    assert yaml.safe_load(by_protocol.json()["data"]["yaml"])["rules"] == []


@pytest.mark.asyncio
async def test_qa_api_logs_filter_and_pagination_boundaries(env) -> None:
    """日志筛选与分页边界：limit=0/超大值、负 offset、only_missed。"""
    config, store, logger = env
    for index in range(5):
        await logger.log({
            "protocol": "http", "summary": f"GET /page/{index}",
            "hit": index % 2 == 0, "latency_ms": index,
        })
    async with api_client(env) as client:
        one = (await client.get("/api/logs", params={"limit": 1})).json()["data"]
        huge = (await client.get("/api/logs", params={"limit": 5000})).json()["data"]
        negative = (await client.get("/api/logs", params={"offset": -10})).json()["data"]
        missed = (await client.get("/api/logs", params={"only_missed": "true"})).json()["data"]
        keyword = (await client.get("/api/logs", params={"keyword": "/page/3"})).json()["data"]
    assert len(one["items"]) == 1
    # 接口回显的是请求参数原值；logger 内部对 limit/offset 做了裁剪
    assert huge["limit"] == 5000 and len(huge["items"]) == 5
    assert negative["offset"] == -10 and len(negative["items"]) == 5
    assert len(missed["items"]) == 2 and missed["total"] == 2
    assert len(keyword["items"]) == 1 and keyword["items"][0]["hit"] is False


@pytest.mark.asyncio
async def test_qa_api_log_detail_invalid_id(env) -> None:
    """日志详情不存在的 ID 应返回明确业务错误。"""
    config, store, logger = env
    async with api_client(env) as client:
        response = await client.get("/api/logs/999999/detail")
    assert response.json()["code"] != 0


@pytest.mark.asyncio
async def test_qa_api_logs_effective_pagination_fields(env) -> None:
    """第二轮回归：limit/offset 回显原值，effective_* 反映实际裁剪结果。"""
    config, store, logger = env
    for index in range(3):
        await logger.log({"protocol": "http", "summary": f"GET /p/{index}", "hit": True})
    async with api_client(env) as client:
        zero = (await client.get("/api/logs", params={"limit": 0, "offset": -5})).json()["data"]
        capped = (await client.get("/api/logs", params={"limit": 5000, "offset": 1})).json()["data"]
    assert zero["limit"] == 0 and zero["offset"] == -5
    assert zero["effective_limit"] == 0 and zero["effective_offset"] == 0
    assert zero["items"] == [] and zero["total"] == 3
    assert capped["limit"] == 5000 and capped["effective_limit"] == 1000
    assert capped["offset"] == 1 and capped["effective_offset"] == 1
    assert len(capped["items"]) == 2
