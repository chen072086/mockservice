"""SQL 语句分类器 + 预设表结构管理 + 结果集/影响行数构造。

不解析完整 AST：用正则与关键字覆盖 pymysql/MySQL CLI 常见语句，保证协议层零错误。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.core.models import MatchContext
from app.core.rule_store import RuleStore


@dataclass
class QueryResult:
    """SQL 执行结果：结果集或 OK 包数据。"""

    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    affected_rows: int = 0
    insert_id: int = 0
    error: str | None = None
    error_code: int = 1064  # 与 MySQL 语义对齐：1064=语法错误，1146=表不存在
    is_ok: bool = True

    @classmethod
    def ok(cls, affected_rows: int = 0, insert_id: int = 0) -> "QueryResult":
        """构造 OK 结果。"""
        return cls(affected_rows=affected_rows, insert_id=insert_id)

    @classmethod
    def err(cls, message: str, code: int = 1064) -> "QueryResult":
        """构造错误结果。"""
        return cls(error=message, error_code=code, is_ok=False)

    @classmethod
    def result(cls, columns: list[str], rows: list[list[Any]]) -> "QueryResult":
        """构造结果集。"""
        return cls(columns=list(columns), rows=[list(r) for r in rows], is_ok=False)


def _normalize(sql: str) -> str:
    """清理注释与结尾分号。"""
    text = str(sql or "").strip()
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"--[^\n]*", " ", text)
    return text.strip().rstrip(";").strip()


def _split_list(text: str, separator: str = ",") -> list[str]:
    """按分隔符切分 SQL 片段，忽略引号与括号内的分隔符。"""
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    current.append(text[index + 1])
                    index += 1
                else:
                    quote = ""
        elif char in ("'", '"', "`"):
            quote = char
            current.append(char)
        elif char == "(":
            depth += 1
            current.append(char)
        elif char == ")":
            depth = max(0, depth - 1)
            current.append(char)
        elif char == separator and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_literal(text: str) -> Any:
    """解析 SQL 字面量。"""
    value = str(text).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        return inner.replace("''", "'").replace("\\'", "'").replace('\\"', '"')
    upper = value.upper()
    if upper == "NULL":
        return None
    if upper == "TRUE":
        return True
    if upper == "FALSE":
        return False
    try:
        if re.fullmatch(r"[-+]?\d+", value):
            return int(value)
        if re.fullmatch(r"[-+]?\d*\.\d+", value):
            return float(value)
    except ValueError:
        pass
    return value


def _compare(left: Any, op: str, right: Any) -> bool:
    """WHERE 条件比较。"""
    if left is None:
        return op in ("!=", "<>") and right is not None
    if op.upper() == "LIKE":
        pattern = str(right).replace("%", ".*").replace("_", ".")
        return re.fullmatch(pattern, str(left), re.IGNORECASE | re.DOTALL) is not None
    if op.upper() == "IN":
        values = right if isinstance(right, list) else [right]
        return any(_compare(left, "=", v) for v in values)
    try:
        a, b = float(left), float(right)
    except (TypeError, ValueError):
        a, b = str(left).lower(), str(right).lower()
    return {
        "=": a == b,
        "==": a == b,
        "!=": a != b,
        "<>": a != b,
        ">": a > b,
        ">=": a >= b,
        "<": a < b,
        "<=": a <= b,
    }.get(op, False)


def _parse_where(where: str) -> list[tuple[str, str, Any]]:
    """解析简单 WHERE 条件列表（AND / OR 均按 AND 处理）。"""
    conditions: list[tuple[str, str, Any]] = []
    text = where.strip()
    if not text:
        return conditions
    text = re.sub(r"\b(AND|OR)\b", " AND ", text, flags=re.IGNORECASE)
    for part in _split_list(text, ","):
        for item in re.split(r"\s+AND\s+", part, flags=re.IGNORECASE):
            item = item.strip().strip("()")
            match = re.match(r"^([\w.]+)\s*(>=|<=|!=|<>|=|>|<|LIKE|IN)\s*(.+)$", item, re.IGNORECASE)
            if match:
                conditions.append(
                    (match.group(1).split(".")[-1], match.group(2), _parse_literal(match.group(3)))
                )
    return conditions


def _row_matches(row: dict[str, Any], conditions: list[tuple[str, str, Any]]) -> bool:
    """检查行是否满足全部 WHERE 条件。"""
    for name, op, expected in conditions:
        if name not in row:
            return False
        if not _compare(row[name], op, expected):
            return False
    return True


@dataclass
class TableSchema:
    """预设表结构。"""

    name: str
    columns: list[str]
    rows: list[dict[str, Any]]
    types: dict[str, str] = field(default_factory=dict)


class SqlSchemaStore:
    """从 protocol='sql' 规则读取表定义，并维护可变会话数据。"""

    def __init__(self, store: RuleStore) -> None:
        self.store = store
        self._state: dict[str, list[dict[str, Any]]] = {}
        self._schema: dict[str, TableSchema] = {}
        self._loaded_version = -1

    @staticmethod
    def _parse_columns(raw: Any) -> tuple[list[str], dict[str, str]]:
        """列定义可为字符串数组或 [{name,type}] 数组。"""
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = [c.strip() for c in raw.split(",") if c.strip()]
        if not isinstance(raw, list):
            raw = []
        names: list[str] = []
        types: dict[str, str] = {}
        for item in raw:
            if isinstance(item, dict):
                name = str(item.get("name", ""))
                if name:
                    names.append(name)
                    types[name] = str(item.get("type", "VARCHAR(255)"))
            else:
                name = str(item)
                if name:
                    names.append(name)
                    types[name] = "VARCHAR(255)"
        return names, types

    async def tables(self) -> dict[str, TableSchema]:
        """按最新规则快照重建表结构（版本变化时）。"""
        version = self.store.version()
        if version == self._loaded_version:
            return self._schema
        schema: dict[str, TableSchema] = {}
        for rule in self.store.list_rules("sql"):
            params = rule.action.params
            name = str(params.get("table", "") or "").strip()
            if not name:
                continue
            columns, types = self._parse_columns(params.get("columns", []))
            rows_raw = params.get("rows", [])
            if isinstance(rows_raw, str):
                try:
                    rows_raw = json.loads(rows_raw) if rows_raw.strip() else []
                except ValueError:
                    rows_raw = []
            rows: list[dict[str, Any]] = []
            for item in rows_raw if isinstance(rows_raw, list) else []:
                if isinstance(item, dict):
                    rows.append({str(k): v for k, v in item.items()})
            if not columns and rows:
                columns = list(rows[0].keys())
            schema[name] = TableSchema(name=name, columns=columns, rows=rows, types=types)
        self._schema = schema
        self._state = {name: [dict(r) for r in table.rows] for name, table in schema.items()}
        self._loaded_version = version
        return schema

    async def match_rule(self, sql: str) -> Any:
        """返回 SQL 命中的规则对象（供日志统计使用）。"""
        from app.core.models import MatchContext

        ctx = MatchContext(
            protocol="sql", request_meta={"sql": sql, "method": "SQL"}, raw_payload=sql.encode("utf-8")
        )
        for rule in self.store.snapshot("sql"):
            if all(matcher.match(ctx) for matcher in rule.matchers):
                return rule
        return None

    async def execute(self, sql: str) -> QueryResult:
        """执行一条 SQL，返回 QueryResult。"""
        text = _normalize(sql)
        upper = text.upper()
        await self.tables()

        if not text:
            return QueryResult.ok()
        if upper.startswith("SELECT @@VERSION") or upper.startswith("SELECT VERSION("):
            return QueryResult.result(["@@version"], [["8.0.30-mock"]])
        if upper.startswith("SELECT DATABASE(") or upper.startswith("SELECT @@DATABASE"):
            return QueryResult.result(["DATABASE()"], [["mockdb"]])
        if upper.startswith("SELECT @@") or " AS " in upper and "FROM" not in upper:
            return QueryResult.result(["value"], [["1"]])
        if upper in ("BEGIN", "START TRANSACTION", "COMMIT", "ROLLBACK", "SET AUTOCOMMIT=1"):
            return QueryResult.ok()
        if upper.startswith("SET ") or upper.startswith("USE ") or upper.startswith("NAMES "):
            return QueryResult.ok()
        if upper.startswith("SHOW "):
            return self._show(text)
        if upper.startswith("DESCRIBE ") or upper.startswith("DESC "):
            name = re.split(r"\s+", text, maxsplit=2)[-1].strip("`")
            return self._describe(name)
        if upper.startswith("CREATE TABLE"):
            name = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?([\w.]+)`?", text, re.IGNORECASE)
            if name:
                table_name = name.group(1).split(".")[-1]
                self._state.setdefault(table_name, [])
                self._schema.setdefault(
                    table_name, TableSchema(name=table_name, columns=[], rows=[])
                )
            return QueryResult.ok()
        if upper.startswith("DROP TABLE") or upper.startswith("TRUNCATE"):
            return QueryResult.ok()
        if upper.startswith("INSERT"):
            return self._insert(text)
        if upper.startswith("UPDATE"):
            return self._update(text)
        if upper.startswith("DELETE"):
            return self._delete(text)
        if upper.startswith("REPLACE"):
            return QueryResult.ok()
        if upper.startswith("SELECT"):
            return self._select(text)
        # 无法识别的语句是真实 SQL 错误，不能用 OK 静默吞掉
        fragment = text[:60] if text else "<empty>"
        return QueryResult.err(
            "You have an error in your SQL syntax; check the manual that corresponds "
            f"to your MySQL server version for the right syntax to use near '{fragment}' at line 1"
        )

    def _show(self, text: str) -> QueryResult:
        """SHOW 系列语句。"""
        upper = text.upper()
        if "DATABASES" in upper:
            return QueryResult.result(["Database"], [["information_schema"], ["mockdb"]])
        if "FULL TABLES" in upper:
            rows = [[name, "BASE TABLE"] for name in self._state]
            return QueryResult.result(["Tables_in_mockdb", "Table_type"], rows)
        if "TABLES" in upper:
            return QueryResult.result(["Tables_in_mockdb"], [[name] for name in self._state])
        if "CREATE TABLE" in upper:
            match = re.search(r"CREATE\s+TABLE\s+`?([\w]+)`?", text, re.IGNORECASE)
            name = match.group(1) if match else ""
            table = self._schema.get(name)
            ddl = f"CREATE TABLE `{name}` (`id` INT)"
            if table and table.columns:
                cols = ", ".join(f"`{c}` VARCHAR(255)" for c in table.columns)
                ddl = f"CREATE TABLE `{name}` ({cols})"
            return QueryResult.result(["Table", "Create Table"], [[name, ddl]])
        if "COLUMNS" in upper or "FIELDS" in upper:
            match = re.search(r"(?:FROM|IN)\s+`?([\w]+)`?", text, re.IGNORECASE)
            return self._describe(match.group(1) if match else "")
        if "VARIABLES" in upper:
            defaults = {
                "autocommit": "ON",
                "character_set_client": "utf8mb4",
                "character_set_connection": "utf8mb4",
                "character_set_results": "utf8mb4",
                "sql_mode": "STRICT_TRANS_TABLES",
                "version": "8.0.30-mock",
            }
            rows = [[key, value] for key, value in defaults.items()]
            if "LIKE" in upper:
                like = re.search(r"LIKE\s+'([^']+)'", text, re.IGNORECASE)
                if like:
                    pattern = like.group(1).replace("%", "")
                    rows = [row for row in rows if pattern in row[0]]
            return QueryResult.result(["Variable_name", "Value"], rows)
        if "WARNINGS" in upper:
            return QueryResult.result(["Level", "Code", "Message"], [])
        return QueryResult.ok()

    def _describe(self, name: str) -> QueryResult:
        """DESCRIBE / SHOW COLUMNS。"""
        table = self._schema.get(name)
        if not table:
            return QueryResult.err(f"Table '{name}' doesn't exist", 1146)
        rows = [
            [col, table.types.get(col, "VARCHAR(255)"), "YES", "", None, ""]
            for col in table.columns
        ]
        return QueryResult.result(
            ["Field", "Type", "Null", "Key", "Default", "Extra"], rows
        )

    def _select(self, text: str) -> QueryResult:
        """SELECT 查询。"""
        match = re.match(r"SELECT\s+(.+?)(?:\s+FROM\s+([\w.]+))?(?:\s+WHERE\s+(.+))?$", text, re.IGNORECASE | re.DOTALL)
        if not match:
            return QueryResult.result(["result"], [["1"]])
        select_clause = match.group(1).strip()
        table_name = (match.group(2) or "").split(".")[-1].strip("`")
        where_raw = match.group(3) or ""
        order_match = re.search(r"\s+ORDER\s+BY\s+([\w]+)\s*(ASC|DESC)?\s*$", where_raw, re.IGNORECASE)
        limit_match = re.search(r"\s+LIMIT\s+(\d+)(?:\s*,\s*(\d+))?\s*$", where_raw, re.IGNORECASE)
        if order_match:
            where_raw = where_raw[: order_match.start()]
        if limit_match:
            where_raw = where_raw[: limit_match.start()]

        if not table_name:
            expression = select_clause.split(" AS ")[0].strip()
            value = _parse_literal(expression)
            return QueryResult.result([expression or "result"], [[value]])

        if table_name not in self._state and table_name not in self._schema:
            return QueryResult.err(f"Table '{table_name}' doesn't exist", 1146)
        rows = self._state.get(table_name, [])
        table = self._schema.get(table_name)
        filtered = [r for r in rows if _row_matches(r, _parse_where(where_raw))]
        if order_match and table:
            column = order_match.group(1)
            reverse = str(order_match.group(2) or "ASC").upper() == "DESC"
            filtered.sort(key=lambda r: _sort_key(r.get(column)), reverse=reverse)
        if limit_match:
            first = int(limit_match.group(1))
            count = int(limit_match.group(2)) if limit_match.group(2) else first
            start = 0 if limit_match.group(2) is None else first
            size = count if limit_match.group(2) else first
            filtered = filtered[start : start + size]

        count_match = re.fullmatch(r"COUNT\s*\(\s*\*\s*\)", select_clause, re.IGNORECASE)
        if count_match:
            return QueryResult.result(["COUNT(*)"], [[len(filtered)]])
        if select_clause == "*":
            columns = list(table.columns) if table else (list(filtered[0].keys()) if filtered else [])
            return QueryResult.result(columns, [[r.get(c) for c in columns] for r in filtered])
        columns = [part.strip().split(" AS ")[0].split(".")[-1].strip("`") for part in _split_list(select_clause)]
        return QueryResult.result(columns, [[r.get(c) for c in columns] for r in filtered])

    @staticmethod
    def _sort_key(value: Any) -> tuple[int, Any]:
        """排序键：None 排最后，数值按数值排。"""
        if value is None:
            return (1, 0)
        if isinstance(value, (int, float)):
            return (0, value)
        return (0, str(value))

    def _insert(self, text: str) -> QueryResult:
        """INSERT INTO table [(cols)] VALUES (...), (...)。"""
        match = re.match(
            r"INSERT\s+(?:INTO\s+)?`?([\w]+)`?\s*(?:\(([^)]*)\))?\s*VALUES\s+(.+)$",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return QueryResult.ok()
        name = match.group(1)
        rows = self._state.setdefault(name, [])
        columns = [c.strip().strip("`") for c in _split_list(match.group(2) or "") if c.strip()]
        if not columns:
            table = self._schema.get(name)
            columns = list(table.columns) if table else []
        inserted = 0
        for group in re.findall(r"\(([^()]*)\)", match.group(3)):
            values = [_parse_literal(v) for v in _split_list(group)]
            row = {col: values[i] if i < len(values) else None for i, col in enumerate(columns)}
            rows.append(row)
            inserted += 1
        first_id = len(rows) if inserted else 0
        return QueryResult.ok(affected_rows=inserted, insert_id=first_id)

    def _update(self, text: str) -> QueryResult:
        """UPDATE table SET col=val,... [WHERE ...]。"""
        match = re.match(
            r"UPDATE\s+`?([\w]+)`?\s+SET\s+(.+?)(?:\s+WHERE\s+(.+))?$",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return QueryResult.ok()
        rows = self._state.get(match.group(1), [])
        assignments: dict[str, Any] = {}
        for item in _split_list(match.group(2)):
            if "=" in item:
                name, value = item.split("=", 1)
                assignments[name.strip().strip("`")] = _parse_literal(value)
        conditions = _parse_where(match.group(3) or "")
        changed = 0
        for row in rows:
            if _row_matches(row, conditions):
                row.update(assignments)
                changed += 1
        return QueryResult.ok(affected_rows=changed)

    def _delete(self, text: str) -> QueryResult:
        """DELETE FROM table [WHERE ...]。"""
        match = re.match(
            r"DELETE\s+FROM\s+`?([\w]+)`?(?:\s+WHERE\s+(.+))?$", text, re.IGNORECASE | re.DOTALL
        )
        if not match:
            return QueryResult.ok()
        name = match.group(1)
        rows = self._state.get(name, [])
        conditions = _parse_where(match.group(2) or "")
        kept = [r for r in rows if not _row_matches(r, conditions)]
        removed = len(rows) - len(kept)
        self._state[name] = kept
        return QueryResult.ok(affected_rows=removed)
