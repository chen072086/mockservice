"""YAML 规则导入/导出接口（支持按协议/标签筛选子集）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Request

from app.api import ok
from app.core.rule_store import RuleStore
from app.core.yaml_io import export_yaml, import_yaml

router = APIRouter(tags=["yaml"])


@router.get("/export")
async def export_rules(
    request: Request, protocol: str = "", tags: str = ""
) -> dict[str, Any]:
    """导出规则为 YAML 文本。"""
    store: RuleStore = request.app.state.store
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    text = export_yaml(
        store.list_rules(), protocol=protocol or None, tags=tag_list or None
    )
    filename = f"rules-{protocol or 'all'}.yaml"
    return ok({"yaml": text, "filename": filename})


@router.post("/import")
async def import_rules(
    request: Request, body: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    """导入 YAML；逐条校验并返回错误行，生效前不写入非法规则。"""
    text = str(body.get("yaml", "") or "")
    overwrite = bool(body.get("overwrite", False))
    rules, errors = import_yaml(text)
    store: RuleStore = request.app.state.store
    created: list[str] = []
    if not errors and rules:
        if overwrite:
            existing_names = {r["name"] for r in rules}
            for current in store.list_rules():
                if current.name in existing_names:
                    await store.delete_rule(current.id)
        for rule in rules:
            created_rule = await store.create_rule(rule)
            created.append(created_rule.id)
    return ok(
        {"created": len(created), "ids": created, "errors": errors, "total": len(rules)},
        "导入完成" if not errors else "导入存在错误",
    )
