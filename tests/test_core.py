"""核心层单测：规则模型/匹配器/动作/模板/存储/日志/YAML。"""
from __future__ import annotations

import pytest

from app.core.action import Action
from app.core.matcher import json_get
from app.core.models import (
    ACTION_REGISTRY,
    MATCHER_REGISTRY,
    ActionResult,
    MatchContext,
    Rule,
    RuleValidationError,
    utc_now,
)
from app.core.template import render_template
from app.core.yaml_io import export_yaml, import_yaml


HTTP_RULE = {
    "protocol": "http",
    "name": "用户查询",
    "priority": 5,
    "enabled": True,
    "tags": ["user"],
    "matchers": [
        {"type": "path", "params": {"pattern": "/api/user/{uid}"}},
        {"type": "method", "params": {"methods": ["GET"]}},
        {"type": "query", "params": {"name": "type", "op": "eq", "value": "vip"}},
        {"type": "body_json", "params": {"path": "$.order.amount", "op": "gt", "value": 100}},
    ],
    "action": {
        "type": "response",
        "params": {
            "status_code": 200,
            "headers": {"Content-Type": "application/json"},
            "body_template": '{"uid":"{{ request.path_params.uid }}","ok":true}',
            "delay_ms": 0,
        },
    },
}


def test_registry_is_single_source() -> None:
    assert set(MATCHER_REGISTRY) == {"http", "ws", "tcp", "soap", "dubbo", "sql"}
    assert set(ACTION_REGISTRY) == set(MATCHER_REGISTRY)
    assert "path" in MATCHER_REGISTRY["http"]
    assert "dubbo_result" in ACTION_REGISTRY["dubbo"]


def test_rule_validation_and_roundtrip() -> None:
    rule = Rule.from_dict(HTTP_RULE)
    assert rule.protocol == "http"
    assert rule.priority == 5
    assert len(rule.matchers) == 4
    restored = Rule.from_dict(rule.to_dict())
    assert restored.to_dict() == rule.to_dict()
    assert match_summary_contains(rule, "/api/user/{uid}")


def match_summary_contains(rule: Rule, value: str) -> bool:
    return value in rule.match_summary()


def test_rule_validation_errors() -> None:
    with pytest.raises(RuleValidationError) as exc:
        Rule.from_dict({"protocol": "ftp", "name": "x"})
    assert "protocol" in str(exc.value)
    broken = dict(HTTP_RULE)
    broken["matchers"] = [{"type": "unknown", "params": {}}]
    with pytest.raises(RuleValidationError) as exc2:
        Rule.from_dict(broken)
    assert "matchers[0].type" in str(exc2.value)


def test_matchers_for_http() -> None:
    rule = Rule.from_dict(HTTP_RULE)
    ctx = MatchContext(
        protocol="http",
        request_meta={
            "path": "/api/user/42",
            "method": "GET",
            "query": {"type": "vip"},
            "headers": {},
            "json": {"order": {"amount": 200}},
        },
        raw_payload=b'{"order":{"amount":200}}',
        variables={},
    )
    assert all(matcher.match(ctx) for matcher in rule.matchers)
    assert ctx.variables["path_params"]["uid"] == "42"
    bad = MatchContext(
        protocol="http",
        request_meta={"path": "/api/user/42", "method": "POST", "query": {"type": "vip"},
                      "headers": {}, "json": {"order": {"amount": 5}}},
        raw_payload=b"",
        variables={},
    )
    assert not all(matcher.match(bad) for matcher in rule.matchers)


def test_json_get_lightweight_jsonpath() -> None:
    data = {"a": {"b": [{"c": 1}, {"c": 2}]}, "x.y": "dot"}
    assert json_get(data, "$.a.b[1].c") == 2
    assert json_get(data, "a.b[0].c") == 1
    assert json_get(data, "$.missing") is not None  # 内部哨兵，布尔判断为 False


@pytest.mark.asyncio
async def test_action_template_and_delay() -> None:
    rule = Rule.from_dict(HTTP_RULE)
    ctx = MatchContext(
        protocol="http",
        request_meta={"path": "/api/user/77", "method": "GET", "query": {}, "headers": {}},
        raw_payload=b"{}",
        variables={"path_params": {"uid": "77"}},
    )
    result: ActionResult = await rule.action.execute(ctx)
    assert result.kind == "response"
    assert result.status_code == 200
    assert '"uid":"77"' in result.body


@pytest.mark.asyncio
async def test_action_sequence_p1_04() -> None:
    action = Action(
        type="response",
        params={
            "body_template": "default",
            "sequence": [
                {"index": 1, "body_template": "first"},
                {"index": 2, "body_template": "second"},
            ],
        },
    )
    ctx = MatchContext(protocol="http", variables={"__call_index": 2})
    assert (await action.execute(ctx)).body == "second"
    ctx.variables["__call_index"] = 1
    assert (await action.execute(ctx)).body == "first"
    ctx.variables["__call_index"] = 9
    assert (await action.execute(ctx)).body == "second"


def test_template_renders_request_variables() -> None:
    ctx = MatchContext(
        protocol="http",
        request_meta={"path": "/x/1", "method": "POST", "query": {"q": "abc"}, "headers": {}},
        raw_payload=b'{"n":3}',
        variables={"path_params": {"id": "1"}},
    )
    text = render_template("{{ request.path_params.id }}-{{ request.query.q }}-{{ request.json.n }}", ctx)
    assert text == "1-abc-3"


@pytest.mark.asyncio
async def test_rule_store_crud_snapshot_and_hits(env) -> None:
    _, store, _ = env
    assert store.version() >= 1
    rule = await store.create_rule(HTTP_RULE)
    assert store.snapshot("http") == [rule]
    assert len(store.snapshot("ws")) == 0
    version_before = store.version()
    updated = await store.update_rule(rule.id, {"name": "新名称", "priority": 1})
    assert updated.name == "新名称"
    assert store.version() > version_before
    await store.incr_hit(rule.id)
    assert store.get_rule(rule.id).hit_count == 1
    await store.toggle(rule.id, False)
    assert store.snapshot("http") == []
    await store.delete_rule(rule.id)
    assert store.list_rules("http") == []


@pytest.mark.asyncio
async def test_logger_log_query_detail(env) -> None:
    _, _, logger = env
    await logger.log({
        "protocol": "http", "source": "127.0.0.1:123", "summary": "GET /api/user",
        "hit": True, "rule_id": "r1", "rule_name": "demo", "latency_ms": 3,
        "request": {"path": "/api/user"}, "response": {"status": 200},
    })
    rows = await logger.query(protocol="http", keyword="user", limit=10)
    assert len(rows) == 1
    assert rows[0]["hit"] is True
    detail = await logger.read_detail(rows[0]["log_file"], rows[0]["log_offset"])
    assert detail["request"]["path"] == "/api/user"
    missed = await logger.query(only_missed=True)
    assert missed == []


def test_yaml_export_import_with_errors() -> None:
    rule = Rule.from_dict(HTTP_RULE)
    text = export_yaml([rule])
    rules, errors = import_yaml(text)
    assert errors == []
    assert len(rules) == 1
    assert rules[0]["name"] == "用户查询"
    assert rules[0]["id"] != rule.id  # 导入采用新 ID
    bad = "rules:\n  - protocol: http\n    name: bad\n    matchers:\n      - type: nope\n        params: {}\n    action:\n      type: response\n      params: {}\n"
    _, bad_errors = import_yaml(bad)
    assert bad_errors and "第 2 行" in bad_errors[0]


def test_utc_now_format() -> None:
    assert utc_now().endswith("Z") and "T" in utc_now()
