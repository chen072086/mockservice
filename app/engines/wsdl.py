"""WSDL 1.1 动态生成：按 soap 规则的 operation 元数据拼装，供 zeep 消费。"""
from __future__ import annotations

from typing import Any
from xml.sax.saxutils import escape

from jinja2 import BaseLoader, Environment

from app.core.models import Rule

_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<wsdl:definitions xmlns:wsdl="http://schemas.xmlsoap.org/wsdl/"
  xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/"
  xmlns:xsd="http://www.w3.org/2001/XMLSchema"
  xmlns:tns="{{ namespace }}"
  targetNamespace="{{ namespace }}"
  name="{{ service }}Service">
  <wsdl:types>
    <xsd:schema targetNamespace="{{ namespace }}" elementFormDefault="qualified">
      {% for op in operations %}
      <xsd:element name="{{ op.name }}">
        <xsd:complexType>
          <xsd:sequence>
            <xsd:any minOccurs="0" maxOccurs="unbounded" processContents="lax"/>
          </xsd:sequence>
        </xsd:complexType>
      </xsd:element>
      <xsd:element name="{{ op.name }}Response">
        <xsd:complexType>
          <xsd:sequence>
            <xsd:element name="result" type="xsd:string" minOccurs="0"/>
          </xsd:sequence>
        </xsd:complexType>
      </xsd:element>
      {% endfor %}
    </xsd:schema>
  </wsdl:types>
  {% for op in operations %}
  <wsdl:message name="{{ op.name }}Request">
    <wsdl:part name="parameters" element="tns:{{ op.name }}"/>
  </wsdl:message>
  <wsdl:message name="{{ op.name }}Response">
    <wsdl:part name="parameters" element="tns:{{ op.name }}Response"/>
  </wsdl:message>
  {% endfor %}
  <wsdl:portType name="{{ service }}PortType">
    {% for op in operations %}
    <wsdl:operation name="{{ op.name }}">
      <wsdl:input message="tns:{{ op.name }}Request"/>
      <wsdl:output message="tns:{{ op.name }}Response"/>
    </wsdl:operation>
    {% endfor %}
  </wsdl:portType>
  <wsdl:binding name="{{ service }}Binding" type="tns:{{ service }}PortType">
    <soap:binding style="document" transport="http://schemas.xmlsoap.org/soap/http"/>
    {% for op in operations %}
    <wsdl:operation name="{{ op.name }}">
      <soap:operation soapAction="{{ op.action }}" style="document"/>
      <wsdl:input><soap:body use="literal"/></wsdl:input>
      <wsdl:output><soap:body use="literal"/></wsdl:output>
    </wsdl:operation>
    {% endfor %}
  </wsdl:binding>
  <wsdl:service name="{{ service }}Service">
    <wsdl:port name="{{ service }}Port" binding="tns:{{ service }}Binding">
      <soap:address location="{{ location }}"/>
    </wsdl:port>
  </wsdl:service>
</wsdl:definitions>
"""

_ENV = Environment(loader=BaseLoader(), autoescape=False, keep_trailing_newline=True)


def _operations(rules: list[Rule]) -> list[dict[str, str]]:
    """从规则中提取 (operation, soapAction) 列表，去重保序。"""
    operations: list[dict[str, str]] = []
    seen: set[str] = set()
    for rule in rules:
        name = ""
        action = ""
        for matcher in rule.matchers:
            if matcher.type == "body_first_element":
                name = str(matcher.params.get("value", "")).strip()
            elif matcher.type == "soap_action":
                action = str(matcher.params.get("value", "")).strip()
        if not name and action:
            name = action.rsplit("/", 1)[-1].rstrip('"')
        if not name:
            name = f"Operation{len(operations) + 1}"
        name = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in name)
        if name in seen:
            continue
        seen.add(name)
        operations.append({"name": name, "action": escape(action or name)})
    if not operations:
        operations.append({"name": "Echo", "action": "Echo"})
    return operations


def build_wsdl(
    service: str,
    rules: list[Rule],
    *,
    location: str = "http://localhost:8001",
    namespace: str = "",
) -> str:
    """生成 WSDL 1.1 文档字符串。"""
    safe_service = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in service or "MockService")
    ns = namespace or f"http://mock.local/soap/{safe_service}"
    return _ENV.from_string(_TEMPLATE).render(
        service=safe_service,
        namespace=ns,
        location=escape(location),
        operations=_operations(rules),
    )
