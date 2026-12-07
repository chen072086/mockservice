# Interface Mock Server

单进程、多协议 Mock 服务端。内置统一规则引擎（匹配条件 → 响应动作），支持 HTTP(S)、WebSocket、TCP、SOAP、Dubbo、MySQL 六种协议，规则保存即生效，所有请求落盘可检索、可回放。

## 1. 快速开始

```bash
pip install -r requirements.txt
python main.py start --all
```

- Web 管理端：<http://127.0.0.1:8080>
- `--only` 启动子集：`python main.py start --only http,ws`
- 端口覆盖：`python main.py start --all --port-config '{"http": 18000}'`
- 指定配置：`python main.py start --all --config ./config.yaml`

默认端口：

| 服务 | 端口 | 服务 | 端口 |
|---|---:|---|---:|
| HTTP | 18000 | HTTPS | 8443 |
| WebSocket | 8765 | TCP | 9000 |
| SOAP | 8001 | Dubbo | 20880 |
| MySQL | 3307 | 管理端 | 8080 |

## 2. 30 秒配置一条规则

1. 打开管理端 → 左侧「HTTP(S)」→「新建规则」。
2. 填写名称，添加匹配条件 `请求路径 = /api/user/{uid}`、`HTTP 方法 = GET`。
3. 响应动作选择「自定义响应」，Body 模板填 `{"uid":"{{ request.path_params.uid }}"}`。
4. 点击「保存并生效」，随后 `curl http://127.0.0.1:18000/api/user/42` 即可看到结果。

规则保存后由 `RuleStore` 写 SQLite 并重建内存快照，版本递增；引擎每次请求直接读最新快照，无需重启（≤1s 生效）。

## 3. 各协议规则速查

| 协议 | 可用匹配类型 | 可用动作 |
|---|---|---|
| HTTP | path、method、query、header、body_json、body_keyword、regex | response（含 fault/sequence 场景化） |
| WebSocket | message_keyword、message_regex、message_json | reply、echo、push（interval_ms 定时推送） |
| TCP | text_keyword、text_regex、hex_prefix | reply（text/hex）、disconnect |
| SOAP | soap_action、body_first_element | response（xml_template）、fault |
| Dubbo | interface、method、param_types | dubbo_result（JSON→Hessian）、dubbo_exception |
| SQL | sql_pattern | sql_result（table / columns / rows / affected_rows） |

TCP 拆包模式在 `reply` 动作的 `frame_mode` 中配置：`delimiter`（默认 `0A`）、`fixed`、`length`、`raw`。

### 3.1 六条真实样例规则（可直接导入）

打开管理端 →「规则列表」→「YAML 导入」，粘贴下面内容即可一次创建 6 条规则；保存后立即生效。字段对应关系：`matchers[].type` 是匹配类型，`action.params` 是响应参数。HTTPS 与 HTTP 共用同一批规则。

```yaml
version: 1
kind: interface-mock-rules
rules:
  - name: HTTP 用户查询
    protocol: http
    priority: 10
    enabled: true
    matchers:
      - type: path
        params: {pattern: "/api/user/{uid}"}
      - type: method
        params: {methods: [GET]}
    action:
      type: response
      params:
        status_code: 200
        headers: {Content-Type: application/json}
        body_template: '{"uid":"{{ request.path_params.uid }}","ok":true}'
        delay_ms: 0

  - name: WS 回复
    protocol: ws
    priority: 10
    enabled: true
    matchers:
      - type: message_keyword
        params: {keyword: ping}
    action:
      type: reply
      params: {payload: pong}

  - name: TCP 文本应答
    protocol: tcp
    priority: 10
    enabled: true
    matchers:
      - type: text_keyword
        params: {keyword: HELLO}
    action:
      type: reply
      params:
        payload: "WORLD\n"
        mode: text
        frame_mode: delimiter
        frame_delimiter: "0A"
        delay_ms: 0

  - name: SOAP GetUser
    protocol: soap
    priority: 10
    enabled: true
    matchers:
      - type: body_first_element
        params: {value: GetUser}
      - type: soap_action
        params: {value: GetUser}
    action:
      type: response
      params:
        xml_template: '<ns:GetUserResponse xmlns:ns="http://mock.local/soap/MockService"><ns:result>mock-user</ns:result></ns:GetUserResponse>'
        status_code: 200
        delay_ms: 0

  - name: Dubbo getUser
    protocol: dubbo
    priority: 10
    enabled: true
    matchers:
      - type: interface
        params: {value: com.example.UserService}
      - type: method
        params: {value: getUser}
      - type: param_types
        params: {value: "Ljava/lang/String;"}
    action:
      type: dubbo_result
      params:
        value: '{"id":7,"name":"mock-user"}'
        delay_ms: 0

  - name: MySQL user 表
    protocol: sql
    priority: 10
    enabled: true
    matchers:
      - type: sql_pattern
        params: {pattern: ".*user.*", flags: I}
    action:
      type: sql_result
      params:
        table: user
        columns: '[{"name":"id","type":"INT"},{"name":"name","type":"VARCHAR(64)"}]'
        rows: '[{"id":1,"name":"alice"}]'
        affected_rows: 0
```

#### HTTP / HTTPS

```bash
curl http://127.0.0.1:18000/api/user/42
curl -k https://127.0.0.1:8443/api/user/42
# {"uid":"42","ok":true}
```

注意：`8080` 是管理端端口，Mock 请求要打 `18000`（HTTPS 为 `8443`）。

#### WebSocket

```bash
python - <<'PY'
import asyncio
from websockets.asyncio.client import connect

async def main():
    async with connect("ws://127.0.0.1:8765") as ws:
        await ws.send("ping")
        print(await ws.recv())  # pong

asyncio.run(main())
PY
```

#### TCP

```bash
python - <<'PY'
import asyncio

async def main():
    reader, writer = await asyncio.open_connection("127.0.0.1", 9000)
    writer.write(b"HELLO\n")
    await writer.drain()
    print(await asyncio.wait_for(reader.read(4096), 2.0))  # b'WORLD\n'
    writer.close()
    await writer.wait_closed()

asyncio.run(main())
PY
```

#### SOAP / WSDL

```bash
python -c "import zeep; c=zeep.Client('http://127.0.0.1:8001/MockService?wsdl'); print(c.service.GetUser())"
# mock-user
```

#### Dubbo

```bash
python - <<'PY'
import asyncio
from app.engines.dubbo_protocol import (
    decode_header, decode_response_body, encode_header, encode_request_body,
)

async def main():
    body = encode_request_body(
        "com.example.UserService", "getUser", ["u7"], param_types="Ljava/lang/String;"
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", 20880)
    writer.write(encode_header(999, len(body), request=True) + body)
    await writer.drain()
    header = decode_header(await asyncio.wait_for(reader.readexactly(16), 5.0))
    response = await asyncio.wait_for(reader.readexactly(header.body_length), 5.0)
    print(decode_response_body(response))  # {'id': 7, 'name': 'mock-user'}
    writer.close()
    await writer.wait_closed()

asyncio.run(main())
PY
```

#### MySQL

```bash
python -c "import pymysql; c=pymysql.connect(host='127.0.0.1',port=3307,user='root',database='mockdb'); cur=c.cursor(); cur.execute('SELECT * FROM user'); print(cur.fetchall())"
# ((1, 'alice'),)
```

SQL 样例的数据写在 `action.params` 的 `table` / `columns` / `rows` 中；`sql_pattern` 只影响日志命中统计。CRUD 改的是服务内存表，重启后会重新按规则初始化。

## 4. 客户端验收示例

```bash
# HTTP
curl http://127.0.0.1:18000/api/user/42

# HTTPS（首次启动自动生成自签证书）
curl -k https://127.0.0.1:8443/api/user/42

# SOAP/WSDL
python -c "import zeep; c=zeep.Client('http://127.0.0.1:8001/MockService?wsdl'); print(c.service.GetUser())"

# MySQL
python -c "import pymysql; c=pymysql.connect(host='127.0.0.1',port=3307,user='root',database='mockdb'); cur=c.cursor(); cur.execute('SELECT * FROM user'); print(cur.fetchall())"
```

WebSocket / TCP / Dubbo 的更多变体（HEX、定长、异常、推送等）见 `tests/`。

## 5. YAML 导入导出

- 管理端规则列表页右上角有「YAML 导出 / YAML 导入」。
- 支持按协议或标签导出子集（`GET /api/yaml/export?protocol=http&tags=user`）。
- 导入逐条校验并在错误信息中标注 YAML 行号；采用新 ID 重建，避免冲突。

## 6. 管理端 API

统一响应体：`{"code": 0, "data": ..., "message": "ok"}`，错误 `code != 0`。

| 路径 | 说明 |
|---|---|
| `GET/POST /api/rules` | 规则列表 / 新建 |
| `PUT/DELETE /api/rules/{id}` | 更新 / 删除 |
| `POST /api/rules/{id}/toggle` | 启用 / 禁用 |
| `POST /api/rules/dry-run` | 规则试算（P1-01） |
| `GET /api/rules/meta` | 协议与 matcher/action 注册表 |
| `GET /api/rules/stats` | 命中统计（P1-09） |
| `GET /api/logs` | 日志分页筛选 |
| `GET /api/logs/{id}/detail` | 日志原文 |
| `POST /api/logs/{id}/replay` | 日志回放 + 规则草稿（P1-02） |
| `GET/POST /api/yaml/export`、`/api/yaml/import` | YAML 导入导出 |
| `GET /api/system/status`、`GET/PUT /api/system/settings` | 状态与设置 |
| `POST /api/system/certs` | 自签证书（P1-03） |

## 7. 运行测试

```bash
python -m pytest tests/ -v
```

测试覆盖：规则模型与匹配器单测、Hessian 编解码往返、Dubbo 字节流、HTTP/WS/TCP/SOAP/MySQL 原生客户端端到端验收。

## 8. 目录结构

```
main.py               CLI 入口
config.yaml           默认配置
app/core/             配置、模型、匹配、动作、模板、存储、日志、YAML、证书
app/engines/          6 个协议引擎 + Hessian/Dubbo/WSDL/SQL 协议层
app/api/              FastAPI 管理端接口
app/web/              原生 HTML/JS/CSS 单页前端
data/ logs/ certs/    运行时生成（SQLite / JSONL / 自签证书）
tests/                验收测试
```

## 9. 说明与限制

- Dubbo 为直连简化仿真，不含注册中心；仅支持 Hessian2 基本类型 + Map/List。
- MySQL 默认使用 `mysql-mimic` 协议层；若导入/启动失败自动切换自研 `HandshakeV10 + COM_QUERY` 协议层（`MysqlBackend` 接口隔离），认证接受任意用户名密码。
- 管理端默认无鉴权，适合内网联调环境。
- HTTPS 使用自签证书，浏览器/客户端需信任或跳过校验。
