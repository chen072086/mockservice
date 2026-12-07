"""RequestLogger：按天 JSONL 落盘（1GB 轮转）+ SQLite 索引表 + 详情读取。

日志写入为 fire-and-forget 语义：任何失败都被吞掉，绝不影响 Mock 响应主流程。
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from .models import utc_now


class RequestLogger:
    """请求日志记录器。"""

    def __init__(
        self,
        db_path: str | Path,
        logs_dir: str | Path,
        *,
        max_bytes: int = 1024 * 1024 * 1024,
        retention_days: int = 7,
        recent_limit: int = 200,
    ) -> None:
        self.db_path = Path(db_path)
        self.logs_dir = Path(logs_dir)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_bytes = int(max_bytes)
        self.retention_days = int(retention_days)
        self.recent_limit = int(recent_limit)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        """初始化日志索引表。"""
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT NOT NULL,
                protocol    TEXT NOT NULL,
                source      TEXT,
                summary     TEXT,
                rule_id     TEXT,
                rule_name   TEXT,
                hit         INTEGER DEFAULT 0,
                latency_ms  INTEGER,
                log_file    TEXT,
                log_offset  INTEGER,
                detail_ref  TEXT
            )
            """
        )
        await self._conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts DESC)")
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_logs_proto ON logs(protocol, ts DESC)"
        )
        await self._conn.commit()

    async def close(self) -> None:
        """关闭数据库连接。"""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _log_path(self, ts: str) -> Path:
        day = ts[:10].replace("-", "") if len(ts) >= 10 else datetime.now(timezone.utc).strftime("%Y%m%d")
        return self.logs_dir / f"{day}.jsonl"

    @staticmethod
    def _rotate(path: Path, max_bytes: int) -> None:
        """超过阈值时把当前文件改名为 .N.jsonl。"""
        if not path.exists() or path.stat().st_size < max_bytes:
            return
        index = 1
        while True:
            target = path.with_name(f"{path.stem}.{index}{path.suffix}")
            if not target.exists():
                break
            index += 1
        os.replace(str(path), str(target))

    async def log(self, entry: dict[str, Any]) -> None:
        """异步落盘一条日志；失败静默忽略。"""
        try:
            payload = dict(entry or {})
            payload.setdefault("ts", utc_now())
            payload.setdefault("protocol", "")
            payload.setdefault("source", "")
            payload.setdefault("summary", "")
            payload.setdefault("hit", False)
            payload.setdefault("latency_ms", 0)
            payload.setdefault("request", {})
            payload.setdefault("response", {})
            payload.setdefault("rule_id", None)
            payload.setdefault("rule_name", None)
            ts = str(payload["ts"])
            path = self._log_path(ts)
            self._rotate(path, self.max_bytes)
            async with self._lock:
                offset = path.stat().st_size if path.exists() else 0
                line = json.dumps(payload, ensure_ascii=False, default=str) + "\n"
                with path.open("ab") as handle:
                    handle.write(line.encode("utf-8"))
                    handle.flush()
                if self._conn is not None:
                    detail_ref = {
                        "protocol": payload.get("protocol"),
                        "service": payload.get("service"),
                        "fault": payload.get("fault"),
                    }
                    await self._conn.execute(
                        """INSERT INTO logs
                           (ts, protocol, source, summary, rule_id, rule_name, hit,
                            latency_ms, log_file, log_offset, detail_ref)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            ts,
                            str(payload.get("protocol", "")),
                            str(payload.get("source", ""))[:255],
                            str(payload.get("summary", ""))[:500],
                            payload.get("rule_id"),
                            payload.get("rule_name"),
                            1 if payload.get("hit") else 0,
                            int(payload.get("latency_ms", 0) or 0),
                            path.name,
                            offset,
                            json.dumps(detail_ref, ensure_ascii=False),
                        ),
                    )
                    await self._conn.commit()
        except Exception:
            return

    async def query(
        self,
        protocol: str | None = None,
        keyword: str | None = None,
        only_missed: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """分页查询日志索引。"""
        if self._conn is None:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if protocol:
            clauses.append("protocol = ?")
            params.append(protocol)
        if keyword:
            clauses.append("(summary LIKE ? OR source LIKE ? OR rule_name LIKE ?)")
            like = f"%{keyword}%"
            params.extend([like, like, like])
        if only_missed:
            clauses.append("hit = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # limit=0 是明确语义：返回 0 条；None 才回落到默认 100。上限 1000。
        raw_limit = 100 if limit is None else int(limit)
        limit = 0 if raw_limit <= 0 else min(raw_limit, 1000)
        offset = max(0, int(offset or 0))
        sql = (
            "SELECT id, ts, protocol, source, summary, rule_id, rule_name, hit, "
            f"latency_ms, log_file, log_offset, detail_ref FROM logs {where} "
            "ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?"
        )
        try:
            async with self._lock:
                cursor = await self._conn.execute(sql, params + [limit, offset])
                rows = await cursor.fetchall()
            return [
                {
                    **dict(row),
                    "hit": bool(row["hit"]),
                    "detail_ref": json.loads(row["detail_ref"] or "{}"),
                }
                for row in rows
            ]
        except Exception:
            return []

    async def count(
        self,
        protocol: str | None = None,
        keyword: str | None = None,
        only_missed: bool = False,
    ) -> int:
        """统计满足筛选条件的日志总数。"""
        if self._conn is None:
            return 0
        clauses: list[str] = []
        params: list[Any] = []
        if protocol:
            clauses.append("protocol = ?")
            params.append(protocol)
        if keyword:
            clauses.append("(summary LIKE ? OR source LIKE ? OR rule_name LIKE ?)")
            like = f"%{keyword}%"
            params.extend([like, like, like])
        if only_missed:
            clauses.append("hit = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            async with self._lock:
                cursor = await self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM logs {where}", params
                )
                row = await cursor.fetchone()
            return int(row["n"]) if row else 0
        except Exception:
            return 0

    async def read_detail(self, log_file: str, log_offset: int) -> dict[str, Any]:
        """根据文件名与字节偏移读取完整请求/响应原文。"""
        try:
            path = (self.logs_dir / str(log_file)).resolve()
            if self.logs_dir.resolve() not in path.parents:
                return {}
            if not path.is_file():
                return {}
            with path.open("rb") as handle:
                handle.seek(max(0, int(log_offset)))
                line = handle.readline()
            return json.loads(line.decode("utf-8")) if line else {}
        except (OSError, ValueError, TypeError):
            return {}

    async def prune(self) -> int:
        """按保留天数清理过期 JSONL 文件与索引，返回删除行数。"""
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        removed = 0
        for path in self.logs_dir.glob("*.jsonl*"):
            try:
                day = datetime.strptime(path.name[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
                if day < cutoff:
                    path.unlink(missing_ok=True)
            except (ValueError, OSError):
                continue
        if self._conn is not None:
            try:
                async with self._lock:
                    cursor = await self._conn.execute(
                        "DELETE FROM logs WHERE ts < ?", (cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),)
                    )
                    removed = cursor.rowcount or 0
                    await self._conn.commit()
            except Exception:
                return 0
        return removed

    async def recent_stats(self) -> dict[str, Any]:
        """返回命中/未命中汇总。"""
        if self._conn is None:
            return {"total": 0, "hit": 0, "missed": 0}
        try:
            async with self._lock:
                cursor = await self._conn.execute(
                    "SELECT COUNT(*) AS total, SUM(hit) AS hit FROM logs"
                )
                row = await cursor.fetchone()
            total = int(row["total"] or 0) if row else 0
            hit = int(row["hit"] or 0) if row else 0
            return {"total": total, "hit": hit, "missed": total - hit}
        except Exception:
            return {"total": 0, "hit": 0, "missed": 0}
