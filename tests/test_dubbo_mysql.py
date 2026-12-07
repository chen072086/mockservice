"""Dubbo Hessian 编解码往返 + 协议字节流 + MySQL/pymysql CRUD 验收。"""
from __future__ import annotations

import asyncio

import pymysql
import pytest

from app.engines.dubbo_engine import DubboEngine
from app.engines.dubbo_protocol import (
    MAGIC,
    STATUS_OK,
    decode_header,
    decode_response_body,
    encode_header,
    encode_request_body,
    encode_response_body,
)
from app.engines.hessian_lite import decode, decode_all, encode
from app.engines.mysql_engine import MysqlEngine
from conftest import running_engine


def test_hessian_roundtrip() -> None:
    cases: list[object] = [
        None, True, False, 0, 31, 1000, 2**40, -2**40, 3.14159,
        "hello", "中文字符串", "x" * 70000,
        b"\x00\x01\xff", [1, "two", None, {"k": "v"}],
        {"id": 1, "name": "mock", "items": [1, 2, 3]},
        {f"k{i}": i for i in range(12)},  # 大于 7 项的 map
    ]
    for value in cases:
        encoded = encode(value)
        decoded, consumed = decode(encoded)
        assert consumed == len(encoded)
        assert decoded == value, f"Hessian 往返失败: {value!r} -> {decoded!r}"


def test_hessian_decode_all_for_dubbo_body() -> None:
    payload = (
        encode("2.0.2") + encode("com.example.UserService") + encode("0.0.0")
        + encode("getUser") + encode("Ljava/lang/String;") + encode("u1")
    )
    assert decode_all(payload) == [
        "2.0.2", "com.example.UserService", "0.0.0", "getUser", "Ljava/lang/String;", "u1"
    ]


def test_dubbo_protocol_header_roundtrip() -> None:
    body = encode_request_body(
        "com.example.UserService", "getUser", ["u1"], param_types="Ljava/lang/String;"
    )
    request = encode_header(12345, len(body), request=True) + body
    header = decode_header(request[:16])
    assert header.magic == MAGIC
    assert header.request_id == 12345
    assert header.body_length == len(body)
    assert header.is_request and header.is_twoway
    response_body = encode_response_body({"id": 1, "name": "u1"})
    response = encode_header(12345, len(response_body), status=STATUS_OK) + response_body
    assert decode_header(response[:16]).status == STATUS_OK
    assert decode_response_body(response[16:]) == {"id": 1, "name": "u1"}


@pytest.mark.asyncio
async def test_dubbo_engine_hessian_roundtrip_over_socket(env) -> None:
    config, store, logger = env
    engine = DubboEngine(store, logger, config)
    port = config.port("dubbo")
    await store.create_rule({
        "name": "Dubbo getUser",
        "protocol": "dubbo",
        "enabled": True,
        "matchers": [
            {"type": "interface", "params": {"value": "com.example.UserService"}},
            {"type": "method", "params": {"value": "getUser"}},
            {"type": "param_types", "params": {"value": "Ljava/lang/String;"}},
        ],
        "action": {
            "type": "dubbo_result",
            "params": {"value": '{"id":7,"name":"mock-user"}', "delay_ms": 0},
        },
    })
    async with running_engine(engine, port):
        body = encode_request_body(
            "com.example.UserService", "getUser", ["u7"], param_types="Ljava/lang/String;"
        )
        request = encode_header(999, len(body), request=True) + body
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request)
        await writer.drain()
        header_bytes = await asyncio.wait_for(reader.readexactly(16), 5.0)
        header = decode_header(header_bytes)
        response_body = await asyncio.wait_for(reader.readexactly(header.body_length), 5.0)
        assert header.request_id == 999
        assert decode_response_body(response_body) == {"id": 7, "name": "mock-user"}
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_mysql_pymysql_handshake_and_crud(env) -> None:
    config, store, logger = env
    engine = MysqlEngine(store, logger, config)
    port = config.port("sql")
    await store.create_rule({
        "name": "MySQL user 表",
        "protocol": "sql",
        "enabled": True,
        "matchers": [{"type": "sql_pattern", "params": {"pattern": ".*user.*", "flags": "I"}}],
        "action": {
            "type": "sql_result",
            "params": {
                "table": "user",
                "columns": '[{"name":"id","type":"INT"},{"name":"name","type":"VARCHAR(64)"}]',
                "rows": '[{"id":1,"name":"alice"}]',
                "affected_rows": 0,
            },
        },
    })
    async with running_engine(engine, port):
        def run_crud() -> None:
            connection = pymysql.connect(
                host="127.0.0.1", port=port, user="root", password="",
                database="mockdb", connect_timeout=8,
            )
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT * FROM user")
                    assert cursor.fetchall() == ((1, "alice"),)
                    cursor.execute("INSERT INTO user (id, name) VALUES (2, 'bob')")
                    cursor.execute("SELECT name FROM user WHERE id = 2")
                    assert cursor.fetchall() == (("bob",),)
                    cursor.execute("UPDATE user SET name = 'bobby' WHERE id = 2")
                    cursor.execute("SELECT name FROM user WHERE id = 2")
                    assert cursor.fetchall() == (("bobby",),)
                    cursor.execute("DELETE FROM user WHERE id = 2")
                    cursor.execute("SELECT COUNT(*) FROM user")
                    assert cursor.fetchone()[0] == 1
                    for statement in ("BEGIN", "COMMIT", "ROLLBACK", "SET AUTOCOMMIT=1"):
                        cursor.execute(statement)
                connection.commit()
            finally:
                connection.close()

        await asyncio.wait_for(asyncio.to_thread(run_crud), 30.0)
