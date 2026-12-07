"""统一规则模型：Rule / Matcher / Action / MatchContext / ActionResult。

本模块是 Rule JSON Schema 的**唯一定义处**：API 校验、引擎匹配、YAML 导入、前端动态表单
都通过 MATCHER_REGISTRY / ACTION_REGISTRY 取元数据，禁止在其它文件重复定义第二份 schema。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

PROTOCOLS: tuple[str, ...] = ("http", "ws", "tcp", "soap", "dubbo", "sql")


class RuleValidationError(ValueError):
    """规则校验失败。message 面向用户，path 指明出错字段。"""

    def __init__(self, message: str, path: str = "") -> None:
        self.path = path
        super().__init__(f"{path}: {message}" if path else message)


def utc_now() -> str:
    """返回 ISO 8601 UTC 时间字符串。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _f(
    name: str,
    label: str,
    kind: str = "text",
    default: Any = "",
    *,
    options: list[str] | None = None,
    hint: str = "",
    required: bool = False,
) -> dict[str, Any]:
    """构造一个前端动态表单字段描述。"""
    return {
        "name": name,
        "label": label,
        "type": kind,
        "default": default,
        "options": options or [],
        "hint": hint,
        "required": required,
    }


# ------------------------------ 注册表（schema 单一来源） ------------------------------

MATCHER_REGISTRY: dict[str, dict[str, dict[str, Any]]] = {
    "http": {
        "path": {
            "label": "请求路径",
            "fields": [_f("pattern", "路径模式", default="/api/demo", required=True,
                          hint="支持 {id} 路径参数与 * 通配，如 /api/user/{uid}")],
        },
        "method": {
            "label": "HTTP 方法",
            "fields": [_f("methods", "方法列表（逗号分隔）", default="GET",
                          hint="GET,POST,PUT,DELETE,PATCH,HEAD,OPTIONS")],
        },
        "query": {
            "label": "查询参数",
            "fields": [
                _f("name", "参数名", required=True),
                _f("op", "比较符", kind="select", default="eq",
                   options=["eq", "ne", "contains", "regex", "exists"]),
                _f("value", "期望值"),
            ],
        },
        "header": {
            "label": "请求头",
            "fields": [
                _f("name", "Header 名", required=True),
                _f("op", "比较符", kind="select", default="eq",
                   options=["eq", "ne", "contains", "regex", "exists"]),
                _f("value", "期望值"),
            ],
        },
        "body_json": {
            "label": "JSON Body 字段",
            "fields": [
                _f("path", "JSONPath", default="$.name", required=True,
                   hint="轻量语法：$.order.amount、$.items[0].id"),
                _f("op", "比较符", kind="select", default="eq",
                   options=["eq", "ne", "gt", "gte", "lt", "lte", "contains", "regex", "exists"]),
                _f("value", "期望值"),
            ],
        },
        "body_keyword": {
            "label": "Body 关键字",
            "fields": [_f("keyword", "关键字", required=True)],
        },
        "regex": {
            "label": "正文正则",
            "fields": [_f("pattern", "正则表达式", required=True)],
        },
    },
    "ws": {
        "message_keyword": {
            "label": "消息包含关键字",
            "fields": [_f("keyword", "关键字", required=True)],
        },
        "message_regex": {
            "label": "消息正则",
            "fields": [_f("pattern", "正则表达式", required=True)],
        },
        "message_json": {
            "label": "消息 JSON 字段",
            "fields": [
                _f("path", "JSONPath", default="$.type", required=True),
                _f("op", "比较符", kind="select", default="eq",
                   options=["eq", "ne", "gt", "gte", "lt", "lte", "contains", "regex", "exists"]),
                _f("value", "期望值"),
            ],
        },
    },
    "tcp": {
        "text_keyword": {
            "label": "文本包含关键字",
            "fields": [_f("keyword", "关键字", required=True)],
        },
        "text_regex": {
            "label": "文本正则",
            "fields": [_f("pattern", "正则表达式", required=True)],
        },
        "hex_prefix": {
            "label": "HEX 前缀",
            "fields": [_f("hex", "十六进制前缀", default="01", required=True,
                          hint="忽略大小写与空格，如 01 03 00")],
        },
    },
    "soap": {
        "soap_action": {
            "label": "SOAPAction",
            "fields": [_f("value", "SOAPAction 值", required=True,
                          hint="支持通配符 *，留空匹配任意")],
        },
        "body_first_element": {
            "label": "Body 首元素",
            "fields": [_f("value", "元素本地名", required=True,
                          hint="如 GetUser，同时作为 WSDL operation 名")],
        },
    },
    "dubbo": {
        "interface": {
            "label": "Dubbo 接口名",
            "fields": [_f("value", "接口全限定名", required=True,
                          hint="如 com.example.UserService")],
        },
        "method": {
            "label": "Dubbo 方法名",
            "fields": [_f("value", "方法名", required=True, hint="如 getUser")],
        },
        "param_types": {
            "label": "参数类型描述串",
            "fields": [_f("value", "参数描述串", required=True,
                          hint="如 Ljava/lang/String;，支持 * 通配")],
        },
    },
    "sql": {
        "sql_pattern": {
            "label": "SQL 语句匹配",
            "fields": [
                _f("pattern", "正则或关键字", default="SELECT.*FROM user", required=True),
                _f("flags", "匹配标志", kind="select", default="I",
                   options=["I", ""]),
            ],
        },
    },
}

ACTION_REGISTRY: dict[str, dict[str, dict[str, Any]]] = {
    "http": {
        "response": {
            "label": "自定义响应",
            "fields": [
                _f("status_code", "状态码", kind="number", default=200),
                _f("headers", "响应头（JSON）", kind="textarea", default='{"Content-Type":"application/json"}'),
                _f("body_template", "响应 Body 模板", kind="textarea", default='{"ok": true}',
                   hint="Jinja2 模板，可用 {{ request.path_params.uid }} 等变量"),
                _f("delay_ms", "固定延迟(ms)", kind="number", default=0),
                _f("delay_jitter_ms", "随机延迟上限(ms)", kind="number", default=0),
                _f("fault", "异常注入", kind="select", default="none",
                   options=["none", "timeout", "disconnect", "5xx", "error"]),
                _f("sequence", "场景化响应（JSON 数组，P1-04）", kind="textarea", default="",
                   hint='[{"index":1,"body_template":"..."},{"index":2,"fault":"timeout"}]'),
            ],
        },
        "fault": {
            "label": "异常注入",
            "fields": [
                _f("fault", "异常类型", kind="select", default="timeout",
                   options=["timeout", "disconnect", "5xx", "error"]),
                _f("delay_ms", "延迟(ms)", kind="number", default=0),
            ],
        },
    },
    "ws": {
        "reply": {
            "label": "消息回复",
            "fields": [
                _f("payload", "回复内容", kind="textarea", default="pong"),
                _f("delay_ms", "延迟(ms)", kind="number", default=0),
            ],
        },
        "echo": {
            "label": "消息回显",
            "fields": [_f("delay_ms", "延迟(ms)", kind="number", default=0)],
        },
        "push": {
            "label": "定时推送",
            "fields": [
                _f("payload", "推送内容", kind="textarea", default="hello"),
                _f("interval_ms", "推送间隔(ms)", kind="number", default=1000),
            ],
        },
    },
    "tcp": {
        "reply": {
            "label": "报文应答",
            "fields": [
                _f("payload", "应答内容", kind="textarea", default="OK"),
                _f("mode", "内容模式", kind="select", default="text", options=["text", "hex"]),
                _f("frame_mode", "拆包模式", kind="select", default="delimiter",
                   options=["delimiter", "fixed", "length", "raw"]),
                _f("frame_delimiter", "分隔符（HEX）", default="0A", hint="默认换行 0A"),
                _f("frame_length", "定长字节数", kind="number", default=8),
                _f("frame_size_bytes", "长度字段字节数", kind="number", default=2),
                _f("frame_byteorder", "字节序", kind="select", default="big", options=["big", "little"]),
                _f("delay_ms", "延迟(ms)", kind="number", default=0),
            ],
        },
        "disconnect": {
            "label": "断开连接",
            "fields": [_f("delay_ms", "延迟(ms)", kind="number", default=0)],
        },
    },
    "soap": {
        "response": {
            "label": "XML 应答",
            "fields": [
                _f("xml_template", "应答 XML 模板", kind="textarea",
                   default="<Envelope><Body><Result>ok</Result></Body></Envelope>"),
                _f("status_code", "状态码", kind="number", default=200),
                _f("delay_ms", "延迟(ms)", kind="number", default=0),
            ],
        },
        "fault": {
            "label": "SOAP Fault",
            "fields": [
                _f("faultcode", "Fault 代码", default="Client"),
                _f("faultstring", "Fault 描述", default="Mock fault"),
                _f("delay_ms", "延迟(ms)", kind="number", default=0),
            ],
        },
    },
    "dubbo": {
        "dubbo_result": {
            "label": "Hessian 返回值",
            "fields": [
                _f("value", "返回值（JSON）", kind="textarea", default='"ok"',
                   hint="JSON 直接映射 Hessian 类型：object→map、array→list"),
                _f("delay_ms", "延迟(ms)", kind="number", default=0),
            ],
        },
        "dubbo_exception": {
            "label": "Dubbo 异常",
            "fields": [
                _f("message", "异常消息", default="mock exception"),
                _f("delay_ms", "延迟(ms)", kind="number", default=0),
            ],
        },
    },
    "sql": {
        "sql_result": {
            "label": "表数据 / 影响行数",
            "fields": [
                _f("table", "表名", default="user", required=True),
                _f("columns", "列定义（JSON 数组）", kind="textarea", default='["id","name"]',
                   hint='["id","name"] 或 [{"name":"id","type":"INT"}]'),
                _f("rows", "行数据（JSON 数组）", kind="textarea", default='[{"id":1,"name":"mock"}]'),
                _f("affected_rows", "默认影响行数", kind="number", default=0),
            ],
        },
    },
}


# ------------------------------ 数据类 ------------------------------

@dataclass
class MatchContext:
    """一次请求的统一上下文，所有协议共用。"""

    protocol: str
    request_meta: dict[str, Any] = field(default_factory=dict)
    raw_payload: bytes = b""
    variables: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """按 UTF-8 解码原始报文，非法字节使用替换符。"""
        return self.raw_payload.decode("utf-8", errors="replace")

    @property
    def json(self) -> Any:
        """尽力把原始报文解析为 JSON，失败返回 None。"""
        import json

        try:
            return json.loads(self.text)
        except (ValueError, TypeError):
            return None

    def meta(self, key: str, default: Any = None) -> Any:
        """安全读取请求元数据。"""
        return self.request_meta.get(key, default)


@dataclass
class ActionResult:
    """Action 执行结果；具体协议引擎解释 kind 字段。"""

    kind: str = "response"
    status_code: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""
    payload: Any = None
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Matcher:
    """单条匹配条件。"""

    type: str
    params: dict[str, Any] = field(default_factory=dict)

    def match(self, ctx: MatchContext) -> bool:
        """委托 matcher.py 中的注册表函数执行匹配。"""
        from .matcher import dispatch as dispatch_matcher

        return dispatch_matcher(self.type, self.params, ctx)

    def summary(self) -> str:
        """生成人类可读的匹配摘要。"""
        p = self.params
        if self.type == "path":
            return str(p.get("pattern", "/"))
        if self.type == "method":
            methods = p.get("methods", [])
            return "/".join(str(m) for m in methods) if isinstance(methods, list) else str(methods)
        if self.type in ("query", "header", "body_json", "message_json"):
            return f"{p.get('name', p.get('path', ''))} {p.get('op', 'eq')} {p.get('value', '')}"
        for key in ("keyword", "pattern", "hex", "value"):
            if p.get(key) not in (None, ""):
                return f"{self.type}={p[key]}"
        return self.type

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "params": dict(self.params)}


@dataclass
class Action:
    """响应动作。"""

    type: str = "response"
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def delay_ms(self) -> float:
        """配置的固定延迟毫秒数。"""
        try:
            return float(self.params.get("delay_ms", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    async def execute(self, ctx: MatchContext) -> ActionResult:
        """执行动作（含延迟注入与 P1-04 场景化序列）。"""
        from .action import execute_action

        return await execute_action(self, ctx)

    def summary(self) -> str:
        """生成人类可读的响应摘要。"""
        p = dict(self.params)
        if "sequence" in p and p["sequence"]:
            return f"sequence({len(p['sequence']) if isinstance(p['sequence'], list) else 1})"
        for key in ("status_code", "payload", "body_template", "xml_template", "table", "value"):
            value = p.get(key)
            if value not in (None, ""):
                text = str(value).replace("\n", " ")
                return f"{self.type}: {text[:48]}"
        fault = p.get("fault")
        return f"{self.type}: {fault}" if fault else self.type

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "params": dict(self.params)}


@dataclass
class Rule:
    """统一规则：多个匹配条件全部满足后执行一个响应动作。"""

    id: str
    protocol: str
    name: str
    priority: int = 100
    enabled: bool = True
    matchers: list[Matcher] = field(default_factory=list)
    action: Action = field(default_factory=lambda: Action())
    tags: list[str] = field(default_factory=list)
    hit_count: int = 0
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "protocol": self.protocol,
            "name": self.name,
            "priority": self.priority,
            "enabled": bool(self.enabled),
            "matchers": [m.to_dict() for m in self.matchers],
            "action": self.action.to_dict(),
            "tags": list(self.tags),
            "hit_count": self.hit_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, new_id: bool = False) -> "Rule":
        """从字典构造 Rule 并校验。"""
        return validate_rule_dict(data, new_id=new_id)

    def match_summary(self) -> str:
        """匹配条件摘要，用于规则列表展示。"""
        return " & ".join(m.summary() for m in self.matchers) if self.matchers else "全部请求"

    def __repr__(self) -> str:
        return f"<Rule {self.protocol}#{self.id[:8]} {self.name}>"


# ------------------------------ 校验 ------------------------------

def _as_str(value: Any, path: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _as_int(value: Any, default: int, path: str) -> int:
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        raise RuleValidationError("必须是整数", path)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuleValidationError("必须是整数", path) from exc


def validate_rule_dict(
    data: Any,
    *,
    new_id: bool = False,
    default_protocol: str | None = None,
) -> Rule:
    """校验规则字典并返回 Rule；失败抛 RuleValidationError（带字段路径）。"""
    if not isinstance(data, dict):
        raise RuleValidationError("规则必须是 JSON 对象")

    protocol = _as_str(data.get("protocol", default_protocol), "protocol").strip().lower()
    if protocol not in PROTOCOLS:
        raise RuleValidationError(
            f"协议必须是 {', '.join(PROTOCOLS)} 之一", "protocol"
        )

    name = _as_str(data.get("name"), "name").strip()
    if not name:
        raise RuleValidationError("名称不能为空", "name")

    priority = _as_int(data.get("priority", 100), 100, "priority")
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise RuleValidationError("必须是布尔值", "enabled")

    tags_raw = data.get("tags", [])
    if tags_raw is None:
        tags_raw = []
    if isinstance(tags_raw, str):
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
    elif isinstance(tags_raw, list):
        tags = [_as_str(t, "tags") for t in tags_raw if _as_str(t, "tags").strip()]
    else:
        raise RuleValidationError("必须是字符串数组", "tags")

    matcher_registry = MATCHER_REGISTRY.get(protocol, {})
    matchers_raw = data.get("matchers", [])
    if matchers_raw is None:
        matchers_raw = []
    if not isinstance(matchers_raw, list):
        raise RuleValidationError("必须是数组", "matchers")
    matchers: list[Matcher] = []
    for index, item in enumerate(matchers_raw):
        path = f"matchers[{index}]"
        if not isinstance(item, dict):
            raise RuleValidationError("必须是对象", path)
        mtype = _as_str(item.get("type"), f"{path}.type").strip().lower()
        if mtype not in matcher_registry:
            raise RuleValidationError(
                f"协议 {protocol} 不支持匹配类型 '{mtype}'，可选：{', '.join(matcher_registry)}",
                f"{path}.type",
            )
        params = item.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RuleValidationError("必须是对象", f"{path}.params")
        mparams = {str(k): v for k, v in params.items()}
        for field_desc in matcher_registry[mtype]["fields"]:
            if field_desc["required"] and not _as_str(mparams.get(field_desc["name"]), "").strip():
                raise RuleValidationError(
                    f"缺少必填项「{field_desc['label']}」", f"{path}.params.{field_desc['name']}"
                )
        matchers.append(Matcher(type=mtype, params=mparams))

    action_registry = ACTION_REGISTRY.get(protocol, {})
    action_raw = data.get("action")
    if not isinstance(action_raw, dict):
        raise RuleValidationError("缺少 action 对象", "action")
    atype = _as_str(action_raw.get("type"), "action.type").strip().lower()
    if atype not in action_registry:
        raise RuleValidationError(
            f"协议 {protocol} 不支持动作类型 '{atype}'，可选：{', '.join(action_registry)}",
            "action.type",
        )
    aparams_raw = action_raw.get("params", {})
    if aparams_raw is None:
        aparams_raw = {}
    if not isinstance(aparams_raw, dict):
        raise RuleValidationError("必须是对象", "action.params")
    aparams = {str(k): v for k, v in aparams_raw.items()}
    for field_desc in action_registry[atype]["fields"]:
        if field_desc["required"] and not _as_str(aparams.get(field_desc["name"]), "").strip():
            raise RuleValidationError(
                f"缺少必填项「{field_desc['label']}」", f"action.params.{field_desc['name']}"
            )
    # 场景化序列做基础结构校验（P1-04）
    sequence = aparams.get("sequence")
    if sequence not in (None, ""):
        if not isinstance(sequence, list):
            raise RuleValidationError("场景化响应必须是数组", "action.params.sequence")
        for seq_index, seq_item in enumerate(sequence):
            if not isinstance(seq_item, dict) or "index" not in seq_item:
                raise RuleValidationError(
                    "每一项必须包含 index 字段", f"action.params.sequence[{seq_index}]"
                )

    rule_id = _as_str(data.get("id"), "id").strip()
    if not rule_id or new_id:
        rule_id = str(uuid.uuid4())

    return Rule(
        id=rule_id,
        protocol=protocol,
        name=name,
        priority=priority,
        enabled=enabled,
        matchers=matchers,
        action=Action(type=atype, params=aparams),
        tags=tags,
        hit_count=_as_int(data.get("hit_count", 0), 0, "hit_count"),
        created_at=_as_str(data.get("created_at"), "created_at") or utc_now(),
        updated_at=_as_str(data.get("updated_at"), "updated_at") or utc_now(),
    )


def sort_rules(rules: list[Rule]) -> list[Rule]:
    """按优先级升序、创建时间升序稳定排序。"""
    return sorted(rules, key=lambda r: (r.priority, r.created_at, r.id))
