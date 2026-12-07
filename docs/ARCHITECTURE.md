# 系统设计文档：Python 多协议 Mock 服务端（interface-mock-server）

> 架构师：高见远 ｜ 输入：docs/PRD.md ｜ 日期：2025（v1.0）
> 已锁定的决策（HTTP/HTTPS 双端口共规则、简化 Dubbo 仿真、MySQL 协议级仿真、SQLite 存储、统一规则引擎、单进程一键启动）全部遵循，不再变更。

---

## Part A：系统设计

### 1. 实现方案与框架选型

#### 1.1 核心技术挑战

| # | 挑战 | 应对策略 |
|---|------|---------|
| C1 | 6 种协议引擎共存于单进程，且规则保存后 ≤1s 热更新 | 全部引擎跑在**同一个 asyncio 事件循环**上，共享同一个进程内 `RuleStore` 内存快照（版本号递增 + 引擎请求时直接读快照），无需 IPC，天然满足 ≤1s 生效 |
| C2 | MySQL 协议级仿真 | 见 1.3 选型评估，主方案 mysql-mimic，自研协议层为 B 计划 |
| C3 | Hessian 序列化无可靠 Py3 库 | **自研 hessian-lite**（仅覆盖 Dubbo 实际用到的类型子集），约 300 行 |
| C4 | HTTP Mock 是动态规则路由，FastAPI 声明式路由不适用 | Mock 端用 Starlette **catch-all 路由**接管任意路径/方法；管理端才用 FastAPI |
| C5 | TCP 无消息边界 | 可插拔 `FrameCodec`（定长/分隔符/长度前缀），按规则静态指定 |
| C6 | SOAP/WSDL 需要生成合法 WSDL 供 zeep 消费 | SOAP 引擎独立监听 8001，复用 Starlette；WSDL 用模板按规则中的 operation 元数据动态拼装 WSDL 1.1 文档 |

#### 1.2 每个协议引擎的实现路径

**① HTTP(S) 引擎（8000/8443，共用规则）**
- 用 **Starlette（uvicorn 运行）** 而非 FastAPI：Mock 端只需一个 catch-all 路由 `Route("/{path:path}", endpoint, methods=[...])`，拿到 `Request` 后交给统一规则引擎处理，框架路由能力反而是负担。
- 双端口 = 同一 Starlette app 跑两个 `uvicorn.Server` 实例，8443 实例传 `ssl_keyfile/ssl_certfile`（P1-03 自签证书用 `cryptography` 生成）。
- HTTPS 与 HTTP 共用 `protocol='http'` 的规则，符合已拍板决策。

**② WebSocket 引擎（8765）**
- 用 **websockets 库**（`websockets.serve`），独立端口而非挂在 Starlette 下：PRD 要求回显/定时推送/心跳是连接级常驻行为，独立引擎更干净。
- ping/pong 由 websockets 库协议层自动保活；按消息内容匹配规则回复；回显模式与定时推送作为规则的 action 类型（`echo` / `push`），引擎内为每个连接维护 asyncio task。

**③ TCP 引擎（9000）**
- `asyncio.start_server` 原始字节流。拆包器 `FrameCodec` 为三个实现类：`FixedLengthCodec` / `DelimiterCodec` / `LengthPrefixCodec`（偏移、长度字段字节数、字节序可配置），由命中规则的拆包配置静态决定（P1-06 会话状态列为增强，不在 P0）。
- 文本/HEX 双模式：文本模式按 utf-8 解码后做关键字/正则匹配；HEX 模式按字节串匹配。

**④ SOAP 引擎（8001）**
- 独立 Starlette app，两个路由：`POST /{service}` 处理 SOAP 请求，`GET /{service}?wsdl` 返回动态生成的 WSDL。
- 解析：**lxml** 处理命名空间（SOAP 1.1/1.2 envelope 不同：`http://schemas.xmlsoap.org/soap/envelope/` vs `http://www.w3.org/2003/05/soap-envelope`）。
- 双路由：优先 `SOAPAction` Header，缺失则取 Body 首子元素的 localname。
- 命中失败/异常时返回结构正确的 SOAP Fault（1.1 用 `Fault/client`，1.2 用 `faultcode/subcode`）。
- WSDL 生成：`wsdl.py` 按规则元数据（operation 名、请求/响应元素名）用字符串模板拼 WSDL 1.1（`document/literal` 风格，zeep 可消费）。

**⑤ Dubbo 引擎（20880，仅直连）**
- `asyncio.start_server` 自实现 **Dubbo 协议**（16 字节头）：

```
偏移  长度  含义
0     2     魔数 0xDABB
2     1     flag：bit7=Req/Res，bit5=Twoway，bit4=Event，低4位=序列化ID(Hessian2=2)
3     1     status：OK=20，CLIENT_TIMEOUT=30，SERVER_ERROR=50 等
4     8     请求 ID（long，大端）
12    4     body 长度（大端）
```

- 请求体（Hessian2 顺序）：dubbo 版本 `"2.0.2"` → service 接口名 → service 版本 `"0.0.0"` → 方法名 → 参数类型描述串（如 `Ljava/lang/String;`）→ 参数值列表。响应体首字节：`RESPONSE_VALUE(0x07)` / `RESPONSE_NULL_VALUE(0x02)` / `RESPONSE_WITH_EXCEPTION(0x00)`。
- 匹配三级：接口名 → 方法名 → 参数类型串（规则 matcher 中配置），命中后用 hessian-lite 序列化预设返回值（JSON 定义映射为 Hessian 类型：object→map、array→list、string/int/long/bool/double/date(ISO 8601)/null 原生支持）。

**⑥ MySQL 引擎（3307）**
- 语句处理：`mysql_schema.py` 内置轻量 SQL 分类器（正则 + 关键字识别，不解析完整 AST）：`SELECT` → 查预设表返回结果集；`INSERT/UPDATE/DELETE` → 返回影响行数（OK 包 affected_rows）；`SHOW/SET/USE/BEGIN/COMMIT/ROLLBACK/SELECT @@version` 等握手期与管理语句返回合法空/固定结果。预设表结构由 `protocol='sql'` 规则承载（列定义 + 行数据）。

**⑦ 管理端（8080）**
- **FastAPI** 提供规则 CRUD、日志查询、YAML 导入导出、试算、统计、设置接口；静态托管 `app/web/` 单页前端（原生 HTML/JS，无构建链）。

#### 1.3 Python 生态库评估与结论

| 协议 | 候选库 | 评估结论 |
|------|--------|---------|
| MySQL 仿真 | `mysql-mimic`（PyPI，纯 Python 异步 MySQL 服务器仿真，API 为「传入查询处理函数，返回结果集」） | ✅ **主方案**：与 pymysql 兼容良好、异步、零协议工作量。⚠️ 维护活跃度一般、对 mysql CLI 的兼容需冒烟验证 → 已把引擎收敛到 `MysqlBackend` 接口之后，**B 计划：自研握手 v10 + mysql_native_password + COM_QUERY 编解码（约 500 行），切换成本 ≤1 天** |
| MySQL 客户端（测试用） | `pymysql` | ✅ 采用，同时作为验收客户端 |
| Hessian | `hessianlib`（仅 Py2）、PyPI `hessian`（Py2 老库） | ❌ 均不可用 → ✅ **自研 `hessian_lite.py`**，覆盖：null/bool/int/long/double/date/string/byte[]/list/map， Dubbo 场景足够 |
| WebSocket | `websockets` | ✅ 采用（事实标准，asyncio 原生） |
| HTTP/Web 管理端 | `fastapi` + `uvicorn[standard]` | ✅ 采用 |
| HTTP Mock 端 | `starlette`（随 fastapi 引入） | ✅ 采用（catch-all 路由） |
| SOAP 解析 | `lxml` vs 标准库 `xml.etree` | ✅ 采用 **lxml**（命名空间/前缀处理远优于 etree，Fault 构造需要） |
| 模板渲染 | `jinja2`（fastapi 自带依赖） | ✅ 采用：响应 Body 模板 + WSDL 模板统一用 Jinja2 |
| YAML | `pyyaml` | ✅ 采用（导入导出格式） |
| SQLite 异步访问 | `aiosqlite` | ✅ 采用（管理端异步读写，规则写入与日志索引统一走它） |
| 自签证书（P1-03） | `cryptography` | ✅ P1 阶段引入，生成自签证书 |
| HTTP 测试客户端（验收） | `httpx`、`requests` | ✅ 仅用于 tests/ |

**requirements.txt（最终依赖清单）**：

```
fastapi>=0.110.0
uvicorn[standard]>=0.29.0
websockets>=12.0
aiosqlite>=0.20.0
mysql-mimic>=0.9.0
pymysql>=1.1.0
pyyaml>=6.0
jinja2>=3.1.0
lxml>=5.0.0
cryptography>=42.0.0
httpx>=0.27.0          # 仅测试用
zeep>=4.2.1            # 仅测试用（SOAP 验收客户端）
pytest>=8.0.0
pytest-asyncio>=0.23.0
```

#### 1.4 架构模式

- **分层架构 + 引擎插件化**：`core`（模型/存储/匹配/动作/日志，协议无关）→ `engines`（每协议一个引擎类，实现统一 `BaseEngine` 接口）→ `api`（管理端 REST）→ `web`（静态单页）。
- 进程内共享内存 + 单事件循环，规则热更新 = 更新内存快照版本号，引擎每次请求读最新快照。

---

### 2. 文件列表及相对路径

```
D:/demo/interfaceMock-service/
├── main.py                        # CLI 入口：start --all / --only / --port-config，汇总各引擎协程
├── requirements.txt               # 第三方依赖清单
├── config.yaml                    # 默认配置（各协议端口、日志路径、证书路径）
├── docs/
│   ├── PRD.md                     # （已有）
│   └── ARCHITECTURE.md            # 本文档
├── app/
│   ├── __init__.py
│   ├── core/
│   │   ├── __init__.py
│   │   ├── config.py              # 配置加载：CLI 参数 > config.yaml > 内置默认
│   │   ├── models.py              # Rule/Matcher/Action dataclass + JSON schema 校验 + 优先级排序
│   │   ├── rule_store.py          # RuleStore：SQLite 持久化 + 内存快照 + 版本号热更新通知 + 命中计数
│   │   ├── matcher.py             # 通用匹配器：路径/通配/查询/Header/Body(JSONPath/关键字)/正则/HEX/接口方法
│   │   ├── action.py              # 动作执行：延迟注入(固定/随机)/超时/断连/5xx/模板渲染/回显/推送
│   │   ├── template.py            # Jinja2 渲染上下文（注入请求变量到响应模板）
│   │   ├── logger.py              # RequestLogger：按天 JSONL 落盘+1GB轮转 + SQLite 日志索引表
│   │   └── yaml_io.py             # YAML 导入(逐条校验并报错误行)/导出(全量或按协议/标签筛选)
│   ├── engines/
│   │   ├── __init__.py
│   │   ├── base.py                # BaseEngine 抽象类：run()/stop() 协程接口 + 规则快照读取
│   │   ├── http_engine.py         # HTTP/HTTPS 双端口 Starlette catch-all 引擎
│   │   ├── ws_engine.py           # WebSocket 引擎（匹配回复/回显/定时推送/心跳）
│   │   ├── tcp_engine.py          # TCP 引擎 + FrameCodec 三种拆包器 + 文本/HEX 匹配
│   │   ├── soap_engine.py         # SOAP 1.1/1.2 解析路由 + Fault 构造
│   │   ├── wsdl.py                # WSDL 1.1 动态生成（按规则 operation 元数据）
│   │   ├── dubbo_protocol.py      # Dubbo 16 字节协议头编解码 + 响应体打包
│   │   ├── hessian_lite.py        # Hessian2 子集编解码器（自研）
│   │   ├── dubbo_engine.py        # Dubbo 直连引擎：协议头解析→Hessian反序列化→三级匹配→应答
│   │   ├── mysql_engine.py        # MySQL 仿真引擎（mysql-mimic 适配层 + MysqlBackend 接口）
│   │   └── mysql_schema.py        # SQL 语句分类器 + 预设表结构管理 + 结果集/影响行数构造
│   ├── api/
│   │   ├── __init__.py
│   │   ├── app.py                 # FastAPI 应用组装 + 静态文件托管 + 统一响应包装
│   │   ├── rules_api.py           # 规则 CRUD/启停/排序/试算(P1-01)/命中统计
│   │   ├── logs_api.py            # 日志分页查询/筛选/详情(从 JSONL 读原文)/回放(P1-02)
│   │   ├── yaml_api.py            # YAML 导入导出接口
│   │   └── system_api.py          # 端口运行状态/设置读写/证书管理(P1-03)
│   └── web/
│       ├── index.html             # 单页前端骨架：侧边栏+内容区
│       ├── app.js                 # 页面渲染/规则表单(按协议动态字段)/日志表格/导入导出交互
│       └── style.css              # 明暗主题样式
├── data/                          # 运行时生成：mock.db(SQLite)
├── logs/                          # 运行时生成：按天 JSONL 请求日志
├── certs/                         # 运行时生成：自签证书(P1-03)
└── tests/
    ├── conftest.py                # 测试夹具：临时库/临时端口起停引擎
    ├── test_core.py               # 规则模型/匹配器/动作/YAML 校验单测
    ├── test_http_ws.py            # httpx + websockets 客户端验收
    ├── test_tcp_soap.py           # socket + zeep 客户端验收
    └── test_dubbo_mysql.py        # hessian 编解码往返 + pymysql CRUD 验收
```

---

### 3. 数据结构和接口

#### 3.1 统一规则模型（类图）

```mermaid
classDiagram
    class Rule {
        +str id
        +str protocol  // http|ws|tcp|soap|dubbo|sql
        +str name
        +int priority  // 数字越小越优先
        +bool enabled
        +list~Matcher~ matchers
        +Action action
        +list~str~ tags
        +int hit_count
        +str created_at
        +str updated_at
        +to_dict() dict
        +from_dict(d) Rule
        +match_summary() str
    }
    class Matcher {
        +str type  // 按协议注册：path|query|header|body_json|body_keyword|regex|message|hex|interface|method|param_types|sql_pattern
        +dict params
        +match(ctx) bool
        +summary() str
    }
    class Action {
        +str type  // response|echo|push|fault|timeout|disconnect|sql_result
        +dict params  // status_code/headers/body_template/delay/delay_jitter/fault/sequence...
        +int delay_ms
        +execute(ctx) Any
        +summary() str
    }
    class RuleStore {
        -list~Rule~ _snapshot
        -int _version
        +async list_rules(protocol) list~Rule~
        +async create_rule(data) Rule
        +async update_rule(id, data) Rule
        +async delete_rule(id) None
        +async toggle(id, enabled) None
        +snapshot(protocol) list~Rule~  // 引擎同步读取，按 priority+enabled 过滤
        +async incr_hit(rule_id) None
        +version() int
    }
    class RequestLogger {
        +async log(entry) None  // fire-and-forget
        +async query(protocol, keyword, only_missed, limit) list
        +async read_detail(log_file, log_offset) dict
        -_write_jsonl(entry) None  // 按天文件 + 1GB 轮转
    }
    class MatchContext {
        +str protocol
        +dict request_meta
        +bytes raw_payload
        +dict variables  // 供模板渲染的请求变量
    }

    Rule "1" *-- "1..*" Matcher : 组合
    Rule "1" *-- "1" Action : 组合
    RuleStore "1" o-- "0..*" Rule : 聚合(内存快照)
    RequestLogger ..> MatchContext : 记录
    Matcher ..> MatchContext : match(ctx)
    Action ..> MatchContext : execute(ctx)
```

#### 3.2 引擎与管理端接口（类图）

```mermaid
classDiagram
    class BaseEngine {
        <<abstract>>
        +str protocol
        +RuleStore store
        +RequestLogger logger
        +run() coroutine*
        +stop() coroutine*
        #rules() list~Rule~  // store.snapshot(self.protocol)
    }
    class HttpEngine {
        -dict _servers  // 两个 uvicorn.Server
        +run() coroutine
        +_handle(request) Response
    }
    class WsEngine {
        +run() coroutine
        +_on_message(ws, msg) None
        +_push_loop(ws, rule) None
    }
    class TcpEngine {
        +run() coroutine
        +_handle_conn(reader, writer) None
        -_pick_codec(rule) FrameCodec
    }
    class FrameCodec {
        <<abstract>>
        +feed(data) tuple~frames, rest~*
        +async_feed(reader) bytes*
    }
    class SoapEngine {
        +run() coroutine
        +_handle_post(request) Response
        +_handle_wsdl(service) str
    }
    class DubboEngine {
        +run() coroutine
        +_handle_conn(reader, writer) None
        +_match(rule, interface, method, param_types) bool
    }
    class MysqlBackend {
        <<interface>>
        +on_connect(session) None
        +on_query(session, sql) QueryResult
    }
    class MysqlEngine {
        -MysqlBackend backend
        +run() coroutine
    }
    class SqlSchemaStore {
        +async tables() dict
        +async execute(sql) QueryResult  // SELECT结果集 / 影响行数 / ERR
    }
    class AdminApp {
        +create_app(store, logger, engines) FastAPI
    }
    class Config {
        +dict ports
        +dict paths
        +load(args) Config
    }

    BaseEngine <|-- HttpEngine
    BaseEngine <|-- WsEngine
    BaseEngine <|-- TcpEngine
    BaseEngine <|-- SoapEngine
    BaseEngine <|-- DubboEngine
    BaseEngine <|-- MysqlEngine
    FrameCodec <|-- TcpEngine : 使用
    MysqlEngine ..|> MysqlBackend : 适配 mysql-mimic
    MysqlEngine --> SqlSchemaStore : 委托语句处理
    AdminApp --> RuleStore : 读写规则
    AdminApp --> RequestLogger : 查询日志
```

#### 3.3 SQLite 表结构

```sql
-- 规则表
CREATE TABLE rules (
    id          TEXT PRIMARY KEY,        -- uuid4
    protocol    TEXT NOT NULL,           -- http|ws|tcp|soap|dubbo|sql
    name        TEXT NOT NULL,
    priority    INTEGER DEFAULT 100,
    enabled     INTEGER DEFAULT 1,
    match_json  TEXT NOT NULL,           -- [{type,params},...]
    action_json TEXT NOT NULL,           -- {type,params}
    tags        TEXT DEFAULT '',         -- 逗号分隔
    hit_count   INTEGER DEFAULT 0,
    created_at  TEXT, updated_at TEXT    -- ISO 8601 UTC
);
CREATE INDEX idx_rules_proto ON rules(protocol, priority);

-- 日志索引表（完整原文在按天 JSONL 文件中，此处只存索引+摘要）
CREATE TABLE logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,           -- ISO 8601 UTC
    protocol    TEXT NOT NULL,
    source      TEXT,                    -- 客户端地址
    summary     TEXT,                    -- 请求摘要：POST /api/user / SELECT ... 前80字符
    rule_id     TEXT, rule_name TEXT,
    hit         INTEGER DEFAULT 0,       -- 1命中/0未命中
    latency_ms  INTEGER,
    log_file    TEXT,                    -- logs/20250101.jsonl
    log_offset  INTEGER,                 -- 该条记录在 JSONL 中的字节偏移
    detail_ref  TEXT                     -- 详情所需补充字段(JSON)
);
CREATE INDEX idx_logs_ts ON logs(ts DESC);
CREATE INDEX idx_logs_proto ON logs(protocol, ts DESC);

-- 设置表（端口覆盖、日志策略、证书信息等 KV）
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
```

#### 3.4 Rule JSON Schema 约定（核心跨文件约定，示例为 HTTP）

```json
{
  "id": "uuid", "protocol": "http", "name": "用户接口Mock",
  "priority": 10, "enabled": true, "tags": ["user"],
  "matchers": [
    {"type": "path", "params": {"pattern": "/api/user/{uid}"}},
    {"type": "method", "params": {"methods": ["GET"]}},
    {"type": "query", "params": {"name": "type", "op": "eq", "value": "vip"}},
    {"type": "body_json", "params": {"path": "$.order.amount", "op": "gt", "value": 100}}
  ],
  "action": {
    "type": "response",
    "params": {
      "status_code": 200,
      "headers": {"Content-Type": "application/json"},
      "body_template": "{\"uid\": \"{{ request.path_params.uid }}\", \"vip\": true}",
      "delay_ms": 0, "delay_jitter_ms": 0,
      "sequence": [{"index": 1, "body_template": "..."}, {"index": 2, "fault": "timeout"}]
    }
  }
}
```

各协议 matcher/type 注册表（`matcher.py` 与 `models.py` 中以 dict 注册，前端表单按注册表动态渲染）：

| 协议 | matcher types | action types |
|------|--------------|--------------|
| http | path、method、query、header、body_json、body_keyword、regex | response（含 fault/sequence 变体） |
| ws | message_keyword、message_regex、message_json | reply、echo、push（interval+payload） |
| tcp | text_keyword、text_regex、hex_prefix | reply（text/hex）、disconnect |
| soap | soap_action、body_first_element | response（xml_template）、fault |
| dubbo | interface、method、param_types | dubbo_result（hessian 值 JSON 表示）、dubbo_exception |
| sql | sql_pattern（正则/语句关键字） | sql_result（表定义+行数据 / affected_rows） |

---

### 4. 程序调用流程

#### 4.1 规则热更新流程

```mermaid
sequenceDiagram
    participant UI as Web前端
    participant API as AdminApp(FastAPI:8080)
    participant RS as RuleStore
    participant DB as SQLite
    participant ENG as 各协议引擎(同进程同事件循环)

    UI->>API: POST /api/rules (规则JSON)
    API->>API: 校验 Rule schema
    API->>RS: create_rule(data)
    RS->>DB: INSERT INTO rules
    RS->>RS: 重建内存快照(按协议/优先级排序) version+1
    RS-->>API: Rule
    API-->>UI: {code:0, data:rule}
    Note over ENG: 引擎无需任何通知——下一次请求进来时<br/>直接调 store.snapshot(protocol) 读最新快照
    UI->>UI: 规则列表刷新
```

> 热更新 ≤1s 的关键：单进程共享内存，引擎**每次请求读取**快照而非缓存规则；快照重建为内存操作（毫秒级）。

#### 4.2 一次 HTTP 请求命中流程

```mermaid
sequenceDiagram
    participant C as 客户端(httpx)
    participant UV as uvicorn:8000
    participant HE as HttpEngine._handle
    participant RS as RuleStore
    participant M as Matcher(s)
    participant A as Action
    participant T as Template(Jinja2)
    participant L as RequestLogger

    C->>UV: POST /api/user?..., body
    UV->>HE: catch-all 路由回调
    HE->>RS: snapshot("http")
    RS-->>HE: 已启用规则(按优先级)
    loop 逐条规则(优先级序)
        HE->>M: matcher.match(ctx)
        M-->>HE: bool
    end
    alt 命中
        HE->>A: action.execute(ctx)
        A->>A: 延迟注入(固定/随机) 或 超时/5xx
        A->>T: 渲染 body_template(注入请求变量)
        T-->>A: 渲染结果
        A-->>HE: Response(status, headers, body)
        HE-->>C: 预设响应
        HE->>L: log(命中, rule_id, 耗时) 异步落盘
    else 全部未命中
        HE-->>C: 404 默认响应
        HE->>L: log(未命中)
    end
```

#### 4.3 一次 MySQL 查询流程

```mermaid
sequenceDiagram
    participant P as pymysql 客户端
    participant ME as MysqlEngine(:3307)
    participant MM as mysql-mimic 协议层
    participant SS as SqlSchemaStore
    participant RS as RuleStore(protocol=sql)
    participant L as RequestLogger

    P->>ME: TCP 连接
    ME->>MM: 交给 mysql-mimic
    MM->>P: Greeting 握手包(v10, mysql_native_password)
    P->>MM: HandshakeResponse(用户名/密码)
    MM->>P: OK 包（认证通过）
    P->>MM: COM_QUERY "SELECT * FROM user WHERE id=1"
    MM->>ME: backend.on_query(session, sql)
    ME->>SS: execute(sql)
    SS->>RS: snapshot("sql") 中取表 user 的列定义与行数据
    SS->>SS: 语句分类(SELECT/INSERT/UPDATE/DELETE/SHOW/BEGIN...)
    SS-->>ME: QueryResult(列+行 或 affected_rows)
    ME->>MM: QueryResult
    MM->>P: ResultSet 包（列定义+行数据）或 OK 包
    P->>P: fetchall() 得到预设数据
    ME->>L: log(sql, 命中规则, 耗时)
```

> `python main.py start --all` 的启动流程：`main.py` 创建事件循环 → 依次构造 7 个服务协程（AdminApp 8080、HttpEngine 8000/8443、WsEngine 8765、TcpEngine 9000、SoapEngine 8001、DubboEngine 20880、MysqlEngine 3307）→ `asyncio.gather` 常驻 → Ctrl-C 统一优雅退出。`--only http,ws` 只构造子集。

---

### 5. 待明确事项（UNCLEAR）

| # | 事项 | 当前假设 |
|---|------|---------|
| 1 | 管理端端口 PRD 未指定 | 假设 **8080**（可配置），与 Mock 端口分离 |
| 2 | mysql-mimic 对 mysql CLI 8.x 的兼容性 | 假设可用；T04 首日冒烟测试，不通过则切换 B 计划自研协议层（接口已预留） |
| 3 | Dubbo 返回值复杂类型（Java POJO） | P0 仅支持 Hessian 基本类型 + Map/List（JSON 可表达的全部类型）；自定义 POJO 类序列化列 P2 |
| 4 | JSONPath 匹配深度 | 使用轻量自实现（`$.a.b[0]` 点/下标语法），不引入 jsonpath-ng 全量语法；如需全量再升级 |
| 5 | WS 定时推送的规则归属 | 假设 push 类规则不参与消息匹配，而是命中连接后常驻推送，规则可被连接的握手/首条消息匹配激活 |
| 6 | YAML 导入时 ID 冲突 | 假设导入采用「新 ID 重建 + 同名提示覆盖可选」策略 |

---

## Part B：任务分解

### 6. Required Packages

见 1.3 节 requirements.txt 清单（fastapi、uvicorn[standard]、websockets、aiosqlite、mysql-mimic、pymysql、pyyaml、jinja2、lxml、cryptography、httpx、zeep、pytest、pytest-asyncio）。

### 7. Task List（按依赖排序，文件级施工清单）

#### T01：项目基础设施 + 统一规则引擎核心（P0）
- **产出文件**：`main.py`、`requirements.txt`、`config.yaml`、`app/__init__.py`、`app/core/__init__.py`、`app/core/config.py`、`app/core/models.py`、`app/core/matcher.py`、`app/core/action.py`、`app/core/template.py`、`app/core/rule_store.py`、`app/core/logger.py`、`app/core/yaml_io.py`、`app/engines/__init__.py`、`app/engines/base.py`
- **内容**：CLI（start --all / --only / --port-config）、配置三级加载、Rule/Matcher/Action 模型与校验、全部协议的 matcher/action 注册表、SQLite 建表、RuleStore 快照热更新、按天 JSONL 日志+轮转+索引、YAML 导入导出、BaseEngine 抽象与 main.py 引擎装配骨架
- **依赖**：无
- **验收**：pytest `tests/test_core.py` 通过；`main.py start --only admin` 管理端口可起

#### T02：HTTP(S) + SOAP 引擎 + Web 管理后台（P0）
- **产出文件**：`app/engines/http_engine.py`、`app/engines/soap_engine.py`、`app/engines/wsdl.py`、`app/api/__init__.py`、`app/api/app.py`、`app/api/rules_api.py`、`app/api/logs_api.py`、`app/api/system_api.py`、`app/api/yaml_api.py`、`app/web/index.html`、`app/web/app.js`、`app/web/style.css`
- **内容**：双端口 catch-all 引擎（含 5xx/超时/延迟注入）、SOAP 1.1/1.2 解析与 Fault、WSDL 动态生成、FastAPI 全部 REST 接口、单页前端（总览/规则页/日志页/设置页，规则表单按协议动态渲染）
- **依赖**：T01
- **验收**：httpx 按规则命中/未命中；zeep 拉取 ?wsdl 并成功调用返回预设 XML；浏览器完成规则 CRUD→命中→日志可见全链路

#### T03：WebSocket + TCP 引擎（P0）
- **产出文件**：`app/engines/ws_engine.py`、`app/engines/tcp_engine.py`
- **内容**：websockets 引擎（消息匹配回复/回显/定时推送/心跳保活）、TCP 三种拆包 FrameCodec、文本/HEX 双模式匹配
- **依赖**：T01
- **验收**：websockets 客户端按消息命中回复；socket 客户端三种拆包模式下均正确收发

#### T04：Dubbo + MySQL 引擎（P0）
- **产出文件**：`app/engines/hessian_lite.py`、`app/engines/dubbo_protocol.py`、`app/engines/dubbo_engine.py`、`app/engines/mysql_engine.py`、`app/engines/mysql_schema.py`
- **内容**：Hessian2 子集编解码（含编解码往返单测）、Dubbo 协议头/请求体解析与响应打包、接口/方法/参数三级匹配、mysql-mimic 接入与 **首日 CLI/pymysql 冒烟测试**、SQL 语句分类器、预设表结构与结果集/影响行数构造
- **依赖**：T01（与 T02/T03 并行）
- **风险预案**：mysql-mimic 冒烟不过 → 按 MysqlBackend 接口切换自研协议层（握手 v10 + native password + COM_QUERY）
- **验收**：hessian 编解码往返测试；模拟 Dubbo 字节流测试；pymysql 完成握手+CRUD 四类语句无协议错误

#### T05：集成联调 + 测试 + 增强（P0/P1）
- **产出文件**：`tests/conftest.py`、`tests/test_core.py`、`tests/test_http_ws.py`、`tests/test_tcp_soap.py`、`tests/test_dubbo_mysql.py`、`README.md`、P1 增强：`app/core/certs.py`（自签证书，P1-03）、规则 sequence 场景化（在 `app/core/action.py` 内，P1-04）、日志回放（`app/api/logs_api.py` 内，P1-02）
- **内容**：端到端验收（PRD 4.4 全部客户端清单）、空规则→建规则→命中 30 秒验收、热更新 ≤1s 验收、README 使用说明
- **依赖**：T01、T02、T03、T04
- **验收**：全部 pytest 通过；6 协议官方客户端直连验收表全绿

### 8. Shared Knowledge（跨文件约定）

1. **统一 API 响应格式**：管理端所有接口返回 `{"code": 0, "data": ..., "message": "ok"}`；错误 `code != 0`，`message` 面向用户（校验错误带行号/字段名）。
2. **Rule JSON Schema**：所有层（API 校验、引擎匹配、YAML 导入、前端表单）共用 `app/core/models.py` 中同一份 schema 定义与注册表，禁止各自实现第二份。
3. **模块导入约定**：包根为 `app/`，引擎之间**禁止互相导入**，只允许导入 `app.core.*`；`main.py` 是唯一组装点。
4. **时间**：一律 ISO 8601 UTC（`2025-01-01T00:00:00Z`），SQLite TEXT 存储。
5. **日志写入**：引擎内一律 `await logger.log(entry)`（内部 fire-and-forget），日志失败**不得**影响 Mock 响应主流程。
6. **热更新实现约定**：引擎每次请求调用 `store.snapshot(protocol)` 取最新快照（同步方法、零拷贝引用），严禁在引擎内缓存规则列表。
7. **端口来源**：引擎一律从 `Config` 取端口，禁止硬编码；默认值在 `config.yaml`，CLI `--port-config` 可覆盖。
8. **异常约定**：`app/core/models.py` 定义 `RuleValidationError`；引擎内部异常必须 catch 并转为「返回错误响应/断连 + 日志记录」，不允许进程崩溃。

### 9. Task Dependency Graph

```mermaid
graph TD
    T01[T01 基础设施+规则引擎核心] --> T02[T02 HTTP/SOAP+Web管理]
    T01 --> T03[T03 WebSocket+TCP]
    T01 --> T04[T04 Dubbo+MySQL]
    T02 --> T05[T05 集成联调+测试]
    T03 --> T05
    T04 --> T05
```

---

## 关键风险备忘

| 风险 | 影响 | 缓解 |
|------|------|------|
| mysql-mimic 兼容性/维护风险 | MySQL 引擎交付 | MysqlBackend 接口隔离 + 首日冒烟 + 自研 B 计划（≤1天切换） |
| Hessian 与 Java 客户端字节级兼容 | Dubbo 直连验收 | hessian_lite 编解码往返单测 + 与真实 Java Dubbo 客户端抓包比对 |
| zeep 对生成 WSDL 的严格校验 | SOAP 验收 | WSDL 模板按 zeep 实测调整；T02 验收以 zeep 通过为准 |
| uvicorn Server 多实例在同一事件循环 | 进程启动失败 | T01 骨架即验证 `asyncio.gather(server.serve(), ...)` 模式 |
