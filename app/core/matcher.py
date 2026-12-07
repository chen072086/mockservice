"""通用匹配器：路径、查询、Header、Body、正则、HEX、协议专用字段。

每个匹配器函数签名统一为 (params: dict, ctx: MatchContext) -> bool，
由 Matcher.match() 通过 dispatch() 调用。匹配器内部异常一律视为不匹配。
"""
from __future__ import annotations

import re
from typing import Any, Callable

from .models import MatchContext

_MISSING = object()


def dispatch(matcher_type: str, params: dict[str, Any], ctx: MatchContext) -> bool:
    """按类型分发匹配，未知类型或未捕获异常均返回 False。"""
    func = MATCHERS.get(str(matcher_type).lower())
    if func is None:
        return False
    try:
        return bool(func(dict(params or {}), ctx))
    except Exception:
        return False


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        import json

        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _case_insensitive_get(mapping: Any, key: str) -> Any:
    """大小写不敏感地从字典取值。"""
    if not isinstance(mapping, dict):
        return _MISSING
    if key in mapping:
        return mapping[key]
    lowered = key.lower()
    for k, v in mapping.items():
        if str(k).lower() == lowered:
            return v
    return _MISSING


def compare(actual: Any, op: str, expected: Any) -> bool:
    """统一比较操作：eq/ne/gt/gte/lt/lte/contains/regex/exists/in。"""
    op = str(op or "eq").lower()
    if op == "exists":
        present = actual is not _MISSING and actual is not None
        return present if str(expected).lower() not in ("false", "0", "no") else not present
    if actual is _MISSING:
        return False
    if op == "eq":
        if isinstance(actual, bool) or isinstance(expected, bool):
            return _text(actual).lower() == _text(expected).lower()
        try:
            return float(actual) == float(expected)
        except (TypeError, ValueError):
            return _text(actual) == _text(expected)
    if op == "ne":
        return not compare(actual, "eq", expected)
    if op in ("gt", "gte", "lt", "lte"):
        try:
            left, right = float(actual), float(expected)
        except (TypeError, ValueError):
            left, right = _text(actual), _text(expected)
        return {
            "gt": left > right,
            "gte": left >= right,
            "lt": left < right,
            "lte": left <= right,
        }[op]
    if op == "contains":
        return _text(expected) in _text(actual)
    if op == "regex":
        return re.search(_text(expected), _text(actual), re.DOTALL) is not None
    if op == "in":
        if isinstance(expected, (list, tuple, set)):
            return any(compare(actual, "eq", item) for item in expected)
        return _text(actual) in _text(expected)
    return compare(actual, "eq", expected)


def json_get(obj: Any, path: str) -> Any:
    """轻量 JSONPath：支持 $.a.b[0].c 形式，缺失返回内部哨兵。"""
    if not path:
        return obj
    expr = str(path).strip()
    if expr.startswith("$"):
        expr = expr[1:]
    expr = expr.lstrip(".")
    if not expr:
        return obj
    tokens: list[str] = []
    for part in expr.split("."):
        remaining = part
        while remaining:
            match = re.match(r"^([^\[]+)", remaining)
            if match and match.group(1):
                tokens.append(match.group(1))
                remaining = remaining[match.end():]
            elif remaining.startswith("["):
                end = remaining.find("]")
                if end < 0:
                    tokens.append(remaining)
                    remaining = ""
                else:
                    raw = remaining[1:end].strip().strip("'\"")
                    tokens.append(raw)
                    remaining = remaining[end + 1:]
            else:
                tokens.append(remaining)
                remaining = ""
    current = obj
    for token in tokens:
        if isinstance(current, dict):
            if token in current:
                current = current[token]
            elif token.isdigit() and str(int(token)) in current:
                current = current[str(int(token))]
            else:
                return _MISSING
        elif isinstance(current, (list, tuple)):
            try:
                current = current[int(token)]
            except (ValueError, IndexError):
                return _MISSING
        else:
            return _MISSING
    return current


def match_path(params: dict[str, Any], ctx: MatchContext) -> bool:
    """路径匹配：精确、{var} 占位、* 通配。占位值写入 ctx.variables.path_params。"""
    pattern = str(params.get("pattern", "/") or "/")
    path = str(ctx.meta("path", "/") or "/")
    if len(pattern) > 1 and pattern.endswith("/"):
        pattern = pattern.rstrip("/")
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    if pattern == path:
        ctx.variables.setdefault("path_params", {})
        return True
    if pattern == "*":
        return True

    pattern_segs = pattern.strip("/").split("/") if pattern != "/" else []
    path_segs = path.strip("/").split("/") if path != "/" else []
    tail_wildcard = bool(pattern_segs and pattern_segs[-1] == "*")
    if tail_wildcard:
        pattern_segs = pattern_segs[:-1]
        if len(path_segs) < len(pattern_segs):
            return False
        path_segs = path_segs[: len(pattern_segs)]
    elif len(pattern_segs) != len(path_segs):
        return False

    captured: dict[str, str] = {}
    for expected, actual in zip(pattern_segs, path_segs):
        if expected.startswith("{") and expected.endswith("}"):
            captured[expected[1:-1]] = actual
        elif expected == "*":
            continue
        elif expected != actual:
            return False
    ctx.variables.setdefault("path_params", {}).update(captured)
    return True


def _match_methods(params: dict[str, Any], ctx: MatchContext) -> bool:
    methods = params.get("methods", [])
    if isinstance(methods, str):
        methods = [m.strip() for m in methods.split(",") if m.strip()]
    if not methods:
        return True
    actual = str(ctx.meta("method", "")).upper()
    return any(str(m).upper() == actual for m in methods)


def _match_query(params: dict[str, Any], ctx: MatchContext) -> bool:
    query = ctx.meta("query", {})
    actual = _case_insensitive_get(query, str(params.get("name", "")))
    return compare(actual, params.get("op", "eq"), params.get("value", ""))


def _match_header(params: dict[str, Any], ctx: MatchContext) -> bool:
    actual = _case_insensitive_get(ctx.meta("headers", {}), str(params.get("name", "")))
    return compare(actual, params.get("op", "eq"), params.get("value", ""))


def _match_body_json(params: dict[str, Any], ctx: MatchContext) -> bool:
    body = ctx.meta("json", ctx.json)
    actual = json_get(body, str(params.get("path", "")))
    return compare(actual, params.get("op", "eq"), params.get("value", ""))


def _match_body_keyword(params: dict[str, Any], ctx: MatchContext) -> bool:
    keyword = str(params.get("keyword", ""))
    return bool(keyword) and keyword in ctx.text


def _match_regex(params: dict[str, Any], ctx: MatchContext) -> bool:
    pattern = str(params.get("pattern", ""))
    return bool(pattern) and re.search(pattern, ctx.text, re.DOTALL) is not None


def _match_message_keyword(params: dict[str, Any], ctx: MatchContext) -> bool:
    keyword = str(params.get("keyword", ""))
    message = _text(ctx.meta("message", ctx.text))
    return bool(keyword) and keyword in message


def _match_message_regex(params: dict[str, Any], ctx: MatchContext) -> bool:
    pattern = str(params.get("pattern", ""))
    message = _text(ctx.meta("message", ctx.text))
    return bool(pattern) and re.search(pattern, message, re.DOTALL) is not None


def _match_message_json(params: dict[str, Any], ctx: MatchContext) -> bool:
    import json

    message = ctx.meta("message", ctx.text)
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except ValueError:
            message = None
    actual = json_get(message, str(params.get("path", "")))
    return compare(actual, params.get("op", "eq"), params.get("value", ""))


def _match_text_keyword(params: dict[str, Any], ctx: MatchContext) -> bool:
    keyword = str(params.get("keyword", ""))
    return bool(keyword) and keyword in ctx.text


def _match_text_regex(params: dict[str, Any], ctx: MatchContext) -> bool:
    pattern = str(params.get("pattern", ""))
    return bool(pattern) and re.search(pattern, ctx.text, re.DOTALL) is not None


def _match_hex_prefix(params: dict[str, Any], ctx: MatchContext) -> bool:
    hex_value = re.sub(r"[\s,]", "", str(params.get("hex", "")))
    if not hex_value:
        return False
    try:
        prefix = bytes.fromhex(hex_value)
    except ValueError:
        return False
    return ctx.raw_payload.startswith(prefix)


def _match_soap_action(params: dict[str, Any], ctx: MatchContext) -> bool:
    expected = str(params.get("value", "")).strip()
    actual = str(ctx.meta("soap_action", ""))
    if not expected:
        return True
    if expected.endswith("*"):
        return actual.startswith(expected[:-1])
    return actual.rstrip('"').endswith(expected) or actual == expected


def _match_first_element(params: dict[str, Any], ctx: MatchContext) -> bool:
    expected = str(params.get("value", "")).strip()
    actual = str(ctx.meta("body_first_element", ""))
    if not expected:
        return True
    if expected.endswith("*"):
        return actual.startswith(expected[:-1])
    return actual == expected


def _match_interface(params: dict[str, Any], ctx: MatchContext) -> bool:
    expected = str(params.get("value", "")).strip()
    actual = str(ctx.meta("interface", ""))
    return True if not expected or expected == "*" else actual == expected


def _match_method(params: dict[str, Any], ctx: MatchContext) -> bool:
    expected = str(params.get("value", "")).strip()
    if expected and expected != "*":
        return str(ctx.meta("method", "")) == expected
    if ctx.protocol == "http":
        return _match_methods(params, ctx)
    return True


def _match_param_types(params: dict[str, Any], ctx: MatchContext) -> bool:
    expected = str(params.get("value", "")).strip()
    actual = str(ctx.meta("param_types", ""))
    if not expected or expected == "*":
        return True
    if expected.endswith("*"):
        return actual.startswith(expected[:-1])
    return actual == expected


def _match_sql_pattern(params: dict[str, Any], ctx: MatchContext) -> bool:
    pattern = str(params.get("pattern", ""))
    if not pattern:
        return True
    flags = re.IGNORECASE if "I" in str(params.get("flags", "I")) else 0
    sql = str(ctx.meta("sql", ctx.text))
    try:
        return re.search(pattern, sql, flags | re.DOTALL) is not None
    except re.error:
        return pattern.lower() in sql.lower()


MATCHERS: dict[str, Callable[[dict[str, Any], MatchContext], bool]] = {
    "path": match_path,
    "method": _match_method,
    "query": _match_query,
    "header": _match_header,
    "body_json": _match_body_json,
    "body_keyword": _match_body_keyword,
    "regex": _match_regex,
    "message_keyword": _match_message_keyword,
    "message_regex": _match_message_regex,
    "message_json": _match_message_json,
    "text_keyword": _match_text_keyword,
    "text_regex": _match_text_regex,
    "hex_prefix": _match_hex_prefix,
    "soap_action": _match_soap_action,
    "body_first_element": _match_first_element,
    "interface": _match_interface,
    "param_types": _match_param_types,
    "sql_pattern": _match_sql_pattern,
}
