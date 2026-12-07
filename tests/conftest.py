"""测试夹具：临时库/日志目录、动态空闲端口、引擎起停。"""
from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import pytest_asyncio

from app.core.config import DEFAULT_CONFIG, Config
from app.core.logger import RequestLogger
from app.core.rule_store import RuleStore


def free_port() -> int:
    """向系统申请一个当前空闲端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_config(tmp_path: Path, **port_overrides: int) -> Config:
    """构造使用临时目录与空闲端口的配置。"""
    ports = {
        "admin": free_port(),
        "http": free_port(),
        "https": free_port(),
        "ws": free_port(),
        "tcp": free_port(),
        "soap": free_port(),
        "dubbo": free_port(),
        "sql": free_port(),
    }
    ports.update(port_overrides)
    config = Config(
        host="127.0.0.1",
        ports=ports,
        paths=dict(DEFAULT_CONFIG["paths"]),
        log=dict(DEFAULT_CONFIG["log"]),
        ssl=dict(DEFAULT_CONFIG["ssl"]),
        root=Path(tmp_path),
    )
    config.ensure_dirs()
    return config


async def wait_port(port: int, timeout: float = 8.0) -> None:
    """等待端口开始监听。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
            return
        except (ConnectionError, OSError):
            await asyncio.sleep(0.03)
    raise TimeoutError(f"端口 {port} 在 {timeout}s 内未就绪")


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[tuple[Config, RuleStore, RequestLogger]]:
    """临时 Config + RuleStore + RequestLogger。"""
    config = make_config(tmp_path)
    store = RuleStore(config.path("db"))
    await store.initialize()
    logger = RequestLogger(
        config.path("db"),
        config.path("logs"),
        max_bytes=config.log["max_bytes"],
        retention_days=config.log["retention_days"],
    )
    await logger.initialize()
    try:
        yield config, store, logger
    finally:
        await logger.close()
        await store.close()


@asynccontextmanager
async def running_engine(engine: Any, port: int | None = None) -> AsyncIterator[Any]:
    """启动引擎并在退出时优雅停止。"""
    task = asyncio.create_task(engine.run(), name=f"test-{engine.protocol}")
    try:
        await wait_port(port if port is not None else engine.port)
        yield engine
    finally:
        await engine.stop()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
