"""YAML 导入导出：全量或按协议/标签子集导出；导入逐条校验并报告错误行。"""
from __future__ import annotations

import uuid
from typing import Any

import yaml

from .models import PROTOCOLS, Rule, RuleValidationError, sort_rules, validate_rule_dict


def export_yaml(
    rules: list[Rule],
    *,
    protocol: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """把规则导出为 YAML 文本。"""
    selected = list(rules)
    if protocol:
        selected = [r for r in selected if r.protocol == protocol]
    if tags:
        wanted = {str(t).strip() for t in tags if str(t).strip()}
        selected = [r for r in selected if wanted.intersection(set(r.tags))]
    document = {
        "version": 1,
        "kind": "interface-mock-rules",
        "rules": [r.to_dict() for r in sort_rules(selected)],
    }
    return yaml.safe_dump(document, allow_unicode=True, sort_keys=False, width=120)


def _line_map(text: str) -> dict[int, int]:
    """解析 YAML 节点，返回 rules 列表索引 -> 源文件行号（从 1 开始）。"""
    try:
        node = yaml.compose(text)
    except yaml.YAMLError:
        return {}
    if node is None:
        return {}
    sequence = node
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value == "rules":
                sequence = value
                break
    if not isinstance(sequence, yaml.SequenceNode):
        return {}
    return {index: item.start_mark.line + 1 for index, item in enumerate(sequence.value)}


def import_yaml(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """导入 YAML，返回 (规则字典列表, 错误信息列表)。

    采用新 ID 重建策略（架构文档 UNCLEAR #6），避免与现有规则 ID 冲突。
    """
    errors: list[str] = []
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else 1
        return [], [f"第 {line} 行 YAML 语法错误: {getattr(exc, 'problem', str(exc))}"]
    if data is None:
        return [], ["YAML 内容为空"]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = data.get("rules")
        if items is None:
            return [], ["缺少 rules 字段"]
        if not isinstance(items, list):
            return [], ["rules 字段必须是数组"]
    else:
        return [], ["YAML 顶层必须是规则数组或含 rules 字段的对象"]

    lines = _line_map(text)
    result: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        label = f"第 {lines.get(index, index + 1)} 行（第 {index + 1} 条规则）"
        if not isinstance(item, dict):
            errors.append(f"{label}: 规则必须是对象")
            continue
        try:
            rule = validate_rule_dict(item, new_id=True)
            result.append(rule.to_dict())
        except RuleValidationError as exc:
            errors.append(f"{label}: {exc}")
        except (ValueError, TypeError) as exc:
            errors.append(f"{label}: 非法字段 {exc}")
    return result, errors


def rules_to_yaml_file(rules: list[Rule], path: str) -> str:
    """导出到指定文件路径并返回绝对路径字符串。"""
    from pathlib import Path

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(export_yaml(rules), encoding="utf-8")
    return str(target.resolve())


def new_rule_id() -> str:
    """生成 UUID4 规则 ID。"""
    return str(uuid.uuid4())
