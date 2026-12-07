"""RuleStore：SQLite 持久化 + 进程内规则快照 + 版本号 + 命中计数。

热更新约定：引擎每次请求调用同步方法 snapshot(protocol) 读取最新快照，
写入方写库后立即重建快照并递增版本号，引擎无需任何通知，天然满足 ≤1s 生效。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import aiosqlite

from .models import Action, Matcher, PROTOCOLS, Rule, RuleValidationError, sort_rules, utc_now


class RuleStore:
    """规则仓库。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._all: dict[str, Rule] = {}
        self._snapshots: dict[str, list[Rule]] = {p: [] for p in PROTOCOLS}
        self._version = 0

    async def initialize(self) -> None:
        """建表并加载全部规则到内存快照。"""
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rules (
                id          TEXT PRIMARY KEY,
                protocol    TEXT NOT NULL,
                name        TEXT NOT NULL,
                priority    INTEGER DEFAULT 100,
                enabled     INTEGER DEFAULT 1,
                match_json  TEXT NOT NULL,
                action_json TEXT NOT NULL,
                tags        TEXT DEFAULT '',
                hit_count   INTEGER DEFAULT 0,
                created_at  TEXT,
                updated_at  TEXT
            )
            """
        )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rules_proto ON rules(protocol, priority)"
        )
        await self._conn.execute(
            "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        await self._conn.commit()
        async with self._lock:
            cursor = await self._conn.execute("SELECT * FROM rules")
            rows = await cursor.fetchall()
            for row in rows:
                try:
                    rule = self._row_to_rule(row)
                    self._all[rule.id] = rule
                except (ValueError, TypeError):
                    continue
            self._rebuild_locked()

    async def close(self) -> None:
        """关闭数据库连接。"""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @staticmethod
    def _row_to_rule(row: Any) -> Rule:
        import json

        matchers_raw = json.loads(row["match_json"] or "[]")
        matchers = [
            Matcher(type=str(item.get("type", "")), params=dict(item.get("params", {})))
            for item in matchers_raw
            if isinstance(item, dict)
        ]
        action_raw = json.loads(row["action_json"] or '{"type":"response","params":{}}')
        action = Action(
            type=str(action_raw.get("type", "response")),
            params=dict(action_raw.get("params", {})),
        )
        return Rule(
            id=row["id"],
            protocol=row["protocol"],
            name=row["name"],
            priority=int(row["priority"]),
            enabled=bool(row["enabled"]),
            matchers=matchers,
            action=action,
            tags=[t for t in str(row["tags"] or "").split(",") if t],
            hit_count=int(row["hit_count"] or 0),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _rebuild_locked(self) -> None:
        """重建全部协议的快照（调用方持有 self._lock）。"""
        grouped: dict[str, list[Rule]] = {p: [] for p in PROTOCOLS}
        for rule in self._all.values():
            grouped.setdefault(rule.protocol, []).append(rule)
        self._snapshots = {
            protocol: tuple(sort_rules([r for r in rules if r.enabled]))
            for protocol, rules in grouped.items()
        }
        self._version += 1

    # ------------------------------ 读接口 ------------------------------

    def snapshot(self, protocol: str) -> list[Rule]:
        """同步返回指定协议已启用规则的有序快照（零拷贝引用）。"""
        return list(self._snapshots.get(protocol, ()))

    def version(self) -> int:
        """返回当前快照版本号。"""
        return self._version

    def get_rule(self, rule_id: str) -> Rule | None:
        """从内存读取单条规则。"""
        return self._all.get(rule_id)

    def list_rules(self, protocol: str | None = None) -> list[Rule]:
        """列出规则，可按协议过滤。"""
        rules = list(self._all.values())
        if protocol:
            rules = [r for r in rules if r.protocol == protocol]
        return sort_rules(rules)

    def stats(self) -> dict[str, Any]:
        """按协议统计规则数与命中数。"""
        result: dict[str, Any] = {
            protocol: {"rules": 0, "enabled": 0, "hits": 0} for protocol in PROTOCOLS
        }
        for rule in self._all.values():
            bucket = result.setdefault(rule.protocol, {"rules": 0, "enabled": 0, "hits": 0})
            bucket["rules"] += 1
            bucket["enabled"] += 1 if rule.enabled else 0
            bucket["hits"] += rule.hit_count
        return result

    # ------------------------------ 写接口 ------------------------------

    async def create_rule(self, data: dict[str, Any]) -> Rule:
        """新建规则，写库后重建快照。"""
        rule = Rule.from_dict(data, new_id=True)
        import json

        async with self._lock:
            if self._conn is None:
                raise RuntimeError("RuleStore 尚未初始化")
            await self._conn.execute(
                """INSERT INTO rules
                   (id, protocol, name, priority, enabled, match_json, action_json,
                    tags, hit_count, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rule.id,
                    rule.protocol,
                    rule.name,
                    rule.priority,
                    1 if rule.enabled else 0,
                    json.dumps([m.to_dict() for m in rule.matchers], ensure_ascii=False),
                    json.dumps(rule.action.to_dict(), ensure_ascii=False),
                    ",".join(rule.tags),
                    rule.hit_count,
                    rule.created_at,
                    rule.updated_at,
                ),
            )
            await self._conn.commit()
            self._all[rule.id] = rule
            self._rebuild_locked()
        return rule

    async def update_rule(self, rule_id: str, data: dict[str, Any]) -> Rule:
        """局部更新规则；未提供的字段保留原值。"""
        existing = self._all.get(rule_id)
        if existing is None:
            raise RuleValidationError("规则不存在", "id")
        merged = existing.to_dict()
        for key, value in dict(data or {}).items():
            if key in ("id", "created_at", "hit_count"):
                continue
            merged[key] = value
        merged["id"] = rule_id
        merged["created_at"] = existing.created_at
        merged["hit_count"] = existing.hit_count
        merged["updated_at"] = utc_now()
        rule = Rule.from_dict(merged)
        import json

        async with self._lock:
            if self._conn is None:
                raise RuntimeError("RuleStore 尚未初始化")
            await self._conn.execute(
                """UPDATE rules SET protocol=?, name=?, priority=?, enabled=?,
                   match_json=?, action_json=?, tags=?, updated_at=? WHERE id=?""",
                (
                    rule.protocol,
                    rule.name,
                    rule.priority,
                    1 if rule.enabled else 0,
                    json.dumps([m.to_dict() for m in rule.matchers], ensure_ascii=False),
                    json.dumps(rule.action.to_dict(), ensure_ascii=False),
                    ",".join(rule.tags),
                    rule.updated_at,
                    rule_id,
                ),
            )
            await self._conn.commit()
            self._all[rule_id] = rule
            self._rebuild_locked()
        return rule

    async def delete_rule(self, rule_id: str) -> None:
        """删除规则。"""
        async with self._lock:
            if self._conn is None:
                raise RuntimeError("RuleStore 尚未初始化")
            await self._conn.execute("DELETE FROM rules WHERE id=?", (rule_id,))
            await self._conn.commit()
            self._all.pop(rule_id, None)
            self._rebuild_locked()

    async def toggle(self, rule_id: str, enabled: bool) -> Rule | None:
        """启用 / 禁用规则。"""
        rule = self._all.get(rule_id)
        if rule is None:
            return None
        return await self.update_rule(rule_id, {"enabled": bool(enabled)})

    async def incr_hit(self, rule_id: str) -> None:
        """命中计数 +1（写库失败不影响内存计数与响应主流程）。"""
        rule = self._all.get(rule_id)
        if rule is not None:
            rule.hit_count += 1
        try:
            async with self._lock:
                if self._conn is not None:
                    await self._conn.execute(
                        "UPDATE rules SET hit_count=hit_count+1 WHERE id=?", (rule_id,)
                    )
                    await self._conn.commit()
        except Exception:
            pass

    async def reset_hits(self) -> None:
        """清空全部命中统计。"""
        async with self._lock:
            if self._conn is None:
                return
            await self._conn.execute("UPDATE rules SET hit_count=0")
            await self._conn.commit()
            for rule in self._all.values():
                rule.hit_count = 0
            self._rebuild_locked()

    # ------------------------------ 设置 KV ------------------------------

    async def set_setting(self, key: str, value: str) -> None:
        """写入设置项。"""
        async with self._lock:
            if self._conn is None:
                return
            await self._conn.execute(
                "INSERT INTO settings(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), str(value)),
            )
            await self._conn.commit()

    async def get_setting(self, key: str, default: str = "") -> str:
        """读取设置项。"""
        if self._conn is None:
            return default
        async with self._lock:
            cursor = await self._conn.execute("SELECT value FROM settings WHERE key=?", (str(key),))
            row = await cursor.fetchone()
            return str(row["value"]) if row else default

    async def all_settings(self) -> dict[str, str]:
        """读取全部设置项。"""
        if self._conn is None:
            return {}
        async with self._lock:
            cursor = await self._conn.execute("SELECT key, value FROM settings")
            rows = await cursor.fetchall()
            return {str(row["key"]): str(row["value"]) for row in rows}
