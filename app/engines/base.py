"""所有协议引擎的抽象基类。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.core.config import Config
from app.core.logger import RequestLogger
from app.core.models import Rule
from app.core.rule_store import RuleStore


class BaseEngine(ABC):
    """协议引擎接口：run/stop 均为协程，规则通过共享 RuleStore 快照读取。"""

    protocol: str = ""

    def __init__(self, store: RuleStore, logger: RequestLogger, config: Config) -> None:
        self.store = store
        self.logger = logger
        self.config = config
        self.host = config.host
        self.running = False

    def rules(self) -> list[Rule]:
        """读取本协议当前已启用规则快照（每次请求调用，禁止缓存）。"""
        return self.store.snapshot(self.protocol)

    @abstractmethod
    async def run(self) -> None:
        """启动引擎并保持常驻。"""

    @abstractmethod
    async def stop(self) -> None:
        """优雅停止引擎。"""

    async def _log(self, **entry: Any) -> None:
        """统一日志入口，异常不影响主流程。"""
        entry.setdefault("protocol", self.protocol)
        await self.logger.log(entry)
