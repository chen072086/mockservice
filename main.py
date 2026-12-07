"""interface-mock-server 命令行入口。

用法：
    python main.py start --all
    python main.py start --only http,ws
    python main.py start --all --port-config '{"http": 18000}'
"""
from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from datetime import datetime, timezone
from typing import Any

import uvicorn

from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.rule_store import RuleStore

ENGINE_ALIASES = {"https": "http", "mysql": "sql"}
ALL_ENGINES = ("http", "ws", "tcp", "soap", "dubbo", "sql")


class UvicornRunner:
    """把 uvicorn.Server 包装成与 BaseEngine 一致的 run/stop 接口。"""

    def __init__(self, app: Any, host: str, port: int, *, name: str = "admin") -> None:
        self.name = name
        self.host = host
        self.port = port
        self.running = False
        self._server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                log_level="warning",
                access_log=False,
                lifespan="off",
            )
        )

    async def run(self) -> None:
        self.running = True
        try:
            await self._server.serve()
        finally:
            self.running = False

    async def stop(self) -> None:
        self._server.should_exit = True


def build_parser() -> argparse.ArgumentParser:
    """构造 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="interface-mock-server", description="Python 多协议 Mock 服务端"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    start = subparsers.add_parser("start", help="启动 Mock 服务")
    start.add_argument("--all", action="store_true", help="启动全部协议引擎")
    start.add_argument("--only", type=str, default="", help="仅启动指定协议，逗号分隔")
    start.add_argument("--port-config", type=str, default="", help="端口覆盖 JSON 字符串或文件路径")
    start.add_argument("--config", type=str, default="", help="指定配置文件路径")
    start.add_argument("--host", type=str, default="", help="覆盖监听地址")
    return parser


def selected_engines(args: argparse.Namespace) -> set[str]:
    """解析 --all / --only 选择的引擎集合；管理端始终可用。"""
    selected: set[str] = {"admin"}
    if getattr(args, "all", False) or not getattr(args, "only", ""):
        selected.update(ALL_ENGINES)
        return selected
    for raw in str(args.only).split(","):
        name = raw.strip().lower()
        if not name:
            continue
        name = ENGINE_ALIASES.get(name, name)
        if name == "admin":
            selected.add("admin")
        elif name in ALL_ENGINES:
            selected.add(name)
        else:
            print(f"[warn] 未知协议 '{raw}'，已忽略")
    return selected


def build_engines(
    selected: set[str],
    store: RuleStore,
    logger: RequestLogger,
    config: Config,
) -> dict[str, Any]:
    """按选择构造引擎实例；引擎类延迟导入，避免无关依赖影响启动。"""
    engines: dict[str, Any] = {}
    if "http" in selected:
        from app.engines.http_engine import HttpEngine

        engines["http"] = HttpEngine(store, logger, config)
    if "ws" in selected:
        from app.engines.ws_engine import WsEngine

        engines["ws"] = WsEngine(store, logger, config)
    if "tcp" in selected:
        from app.engines.tcp_engine import TcpEngine

        engines["tcp"] = TcpEngine(store, logger, config)
    if "soap" in selected:
        from app.engines.soap_engine import SoapEngine

        engines["soap"] = SoapEngine(store, logger, config)
    if "dubbo" in selected:
        from app.engines.dubbo_engine import DubboEngine

        engines["dubbo"] = DubboEngine(store, logger, config)
    if "sql" in selected:
        from app.engines.mysql_engine import MysqlEngine

        engines["sql"] = MysqlEngine(store, logger, config)
    return engines


async def serve(args: argparse.Namespace) -> None:
    """组装并运行所有常驻服务。"""
    config = Config.load(args)
    store = RuleStore(config.path("db"))
    await store.initialize()
    logger = RequestLogger(
        config.path("db"),
        config.path("logs"),
        max_bytes=int(config.log.get("max_bytes", 1024**3)),
        retention_days=int(config.log.get("retention_days", 7)),
        recent_limit=int(config.log.get("recent_limit", 200)),
    )
    await logger.initialize()

    selected = selected_engines(args)
    engines = build_engines(selected, store, logger, config)

    if "admin" in selected:
        from app.api.app import create_app

        admin_app = create_app(store, logger, config, engines)
        engines["admin"] = UvicornRunner(
            admin_app, config.host, config.port("admin"), name="admin"
        )

    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[mock] 规则库: {config.path('db')}")
    print(f"[mock] 已启用引擎: {', '.join(sorted(engines))}")
    for name, engine in sorted(engines.items()):
        port = getattr(engine, "port", None)
        print(f"[mock]   {name}: {config.host}:{port}")

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    tasks: list[asyncio.Task[Any]] = []
    for name, engine in engines.items():
        try:
            task = asyncio.create_task(engine.run(), name=f"engine-{name}")
            tasks.append(task)
        except Exception as exc:
            print(f"[error] 引擎 {name} 启动失败: {exc}")

    print(f"[mock] 服务已启动 ({started})，管理端 http://127.0.0.1:{config.port('admin')}")
    try:
        stop_task = asyncio.create_task(stop_event.wait())
        done, _ = await asyncio.wait(
            tasks + [stop_task], return_when=asyncio.FIRST_COMPLETED
        )
        stop_task.cancel()
        for task in done:
            if task is not stop_task and task.cancelled() is False:
                exc = task.exception()
                if exc:
                    print(f"[error] 引擎异常退出: {task.get_name()}: {exc}")
    except KeyboardInterrupt:
        print("[mock] 收到 KeyboardInterrupt")
    finally:
        print("[mock] 正在优雅停止...")
        for task in tasks:
            task.cancel()
        for engine in engines.values():
            try:
                await engine.stop()
            except Exception as exc:
                print(f"[warn] 停止引擎失败: {exc}")
        await asyncio.gather(*tasks, return_exceptions=True)
        await logger.close()
        await store.close()
        print("[mock] 已停止")


def main() -> None:
    """程序入口。"""
    args = build_parser().parse_args()
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
