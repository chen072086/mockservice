"""配置加载：CLI 参数 > config.yaml > 内置默认值。

所有引擎从 Config 读取端口与路径，禁止在引擎内硬编码端口。
"""
from __future__ import annotations

import json
import os
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "0.0.0.0",
    "ports": {
        "admin": 8080,
        "http": 8000,
        "https": 8443,
        "ws": 8765,
        "tcp": 9000,
        "soap": 8001,
        "dubbo": 20880,
        "sql": 3307,
    },
    "paths": {
        "db": "data/mock.db",
        "logs": "logs",
        "certs": "certs",
        "yaml": "data/rules.yaml",
    },
    "log": {
        "retention_days": 7,
        "max_bytes": 1024 * 1024 * 1024,
        "recent_limit": 200,
    },
    "ssl": {
        "cert": "certs/server.crt",
        "key": "certs/server.key",
        "auto_generate": True,
    },
}


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """递归合并配置字典，override 中的值覆盖 base。"""
    result = deepcopy(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


@dataclass
class Config:
    """运行时配置。"""

    host: str = "0.0.0.0"
    ports: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_CONFIG["ports"]))
    paths: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CONFIG["paths"]))
    log: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_CONFIG["log"]))
    ssl: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_CONFIG["ssl"]))
    root: Path = field(default_factory=lambda: Path(__file__).resolve().parents[2])

    @classmethod
    def load(
        cls,
        args: Any = None,
        *,
        root: str | Path | None = None,
        config_file: str | Path | None = None,
    ) -> "Config":
        """按 CLI > config.yaml > 默认值 的顺序加载配置。"""
        project_root = Path(root).resolve() if root else Path(__file__).resolve().parents[2]
        raw = deepcopy(DEFAULT_CONFIG)

        file_path = config_file or (
            getattr(args, "config", None) if args is not None else None
        ) or (project_root / "config.yaml")
        file_path = Path(file_path)
        if not file_path.is_absolute():
            file_path = project_root / file_path
        if file_path.is_file():
            try:
                loaded = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
                if not isinstance(loaded, Mapping):
                    raise ValueError("配置文件顶层必须是映射结构")
                raw = _deep_merge(raw, loaded)
            except (OSError, ValueError, yaml.YAMLError) as exc:
                print(f"[config] 读取配置文件失败，使用默认值: {exc}")

        # CLI --port-config 支持 JSON 字符串或 JSON/YAML 文件路径
        port_config = getattr(args, "port_config", None) if args is not None else None
        if port_config:
            try:
                if str(port_config).strip().startswith("{"):
                    override = json.loads(str(port_config))
                else:
                    p = Path(str(port_config))
                    if not p.is_absolute():
                        p = project_root / p
                    override = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                if isinstance(override, Mapping):
                    ports = override.get("ports", override)
                    if isinstance(ports, Mapping):
                        raw["ports"].update(
                            {str(k): int(v) for k, v in ports.items()}
                        )
            except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
                print(f"[config] 解析 --port-config 失败，忽略: {exc}")

        cli_host = getattr(args, "host", None) if args is not None else None
        if cli_host:
            raw["host"] = cli_host

        cfg = cls(
            host=str(raw.get("host", "0.0.0.0")),
            ports={str(k): int(v) for k, v in dict(raw.get("ports", {})).items()},
            paths={str(k): str(v) for k, v in dict(raw.get("paths", {})).items()},
            log=dict(raw.get("log", {})),
            ssl=dict(raw.get("ssl", {})),
            root=project_root,
        )
        cfg.ensure_dirs()
        return cfg

    def ensure_dirs(self) -> None:
        """确保运行时目录存在。"""
        for name in ("db", "logs", "certs", "yaml"):
            value = self.paths.get(name)
            if not value:
                continue
            target = self.resolve_path(value)
            directory = target.parent if name in ("db", "yaml") else target
            directory.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, value: str) -> Path:
        """把相对路径解析为基于项目根目录的绝对路径。"""
        path = Path(value)
        return path if path.is_absolute() else (self.root / path)

    def port(self, name: str) -> int:
        """取指定服务的监听端口，未配置时抛 ValueError。"""
        if name not in self.ports:
            raise ValueError(f"未配置的端口项: {name}")
        return int(self.ports[name])

    def path(self, name: str) -> Path:
        """取指定运行时路径的绝对路径。"""
        if name not in self.paths:
            raise ValueError(f"未配置的路径项: {name}")
        return self.resolve_path(self.paths[name])

    def as_dict(self) -> dict[str, Any]:
        """导出为可 JSON 序列化的字典。"""
        return {
            "host": self.host,
            "ports": dict(self.ports),
            "paths": dict(self.paths),
            "log": dict(self.log),
            "ssl": dict(self.ssl),
        }
