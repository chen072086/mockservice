# QA 独立验证报告：Python 多协议 Mock 服务端（最终版）

| 项目 | 内容 |
|---|---|
| QA 工程师 | 严过关（fresh eyes 独立验证，不依赖工程师自测结论） |
| 被测版本 | 项目根目录 `D:/demo/interfaceMock-service`，含工程师第二轮修复 |
| 依据 | `docs/PRD.md` P0/P1 清单与 4.4 验收标准、`docs/ARCHITECTURE.md` |
| 测试环境 | `C:/Users/demo/.workbuddy/binaries/python/envs/default/Scripts/python.exe`，pytest 8.x |
| 新增测试 | `tests/test_qa_edge_cases.py`（44 项独立边界/异常用例） |
| 测试轮次 | 第 1 轮发现缺陷 → 工程师修复 → 第 2 轮回归，**全部通过** |
| 最终结论 | **PASS** |

---

## 一、执行摘要

| 测试集 | 用例数 | 第 1 轮 | 第 2 轮 | 说明 |
|---|---:|---:|---:|---|
| 工程师原有套件（test_core / test_http_ws / test_tcp_soap / test_dubbo_mysql） | 25 | 25 通过 | 25 通过 | 独立复跑确认，结果属实 |
| QA 新增边界套件 `tests/test_qa_edge_cases.py` | 44 | 38 通过 / 5 失败（首轮为 43 项，回归新增 1 项） | 44 通过 | 缺陷已全部关闭 |
| **合计** | **69** | **63/68 = 92.6%** | **69/69 = 100%** | 无新增回归 |

回归执行命令：

```bash
cd D:/demo/interfaceMock-service
C:/Users/demo/.workbuddy/binaries/python/envs/default/Scripts/python.exe -m pytest -q \
  --basetemp=D:/demo/interfaceMock-service/test-output/qa-pytest-r2c
# 结果：69 passed, 1 warning in 28.76s
```

> 说明：首次按 `qa-pytest-tmp2` 目录执行时，该目录已存在且沙箱拒绝清理，导致夹具批量报错（非源码问题）；改用全新 basetemp 目录后全套通过。该 warning 为 anyio 插件在 pytest 10 前的弃用提示，与被测代码无关。

智能路由判定：

- **测试代码 Bug（QA 自行修复，2 处）**：日志分页用例对接口回显语义的假设错误——`/api/logs` 回显原始 `limit`/`offset`，裁剪发生在 `logger.query()`；已修正断言，并在第二轮新增 `effective_*` 字段专项用例。
- **源码 Bug（5 项，已由工程师修复并回归关闭）**：见第三节。
- QA 全程未修改任何源码。

---

## 二、测试范围与用例清单

### 2.1 PRD P0 覆盖核对

| P0 ID | 需求 | 覆盖方式 | 结论 |
|---|---|---|---|
| P0-01 | CLI 一键启动/停止、`--only`、`--port-config` | `--help` 核对参数面；进程级起停依赖工程师冒烟 | 通过（见 R1） |
| P0-02 | 统一规则引擎 CRUD/启停/优先级 | 管理端 API CRUD + 快照热更新用例 | 通过 |
| P0-03 | 规则热更新 ≤1s | HTTP 引擎运行中改规则，下一次请求即生效 | 通过 |
| P0-04 | 全协议请求日志落盘 | 引擎日志 + `/api/logs` 查询/详情/筛选 | 通过 |
| P0-05 | Web 管理界面 | 管理端 REST 接口独立验证；页面 UI 未做浏览器走查 | 通过（见 R2） |
| P0-06 | YAML 导入/导出、错误行提示 | 语法错误行号、非法规则原子性、协议/标签筛选 | 通过 |
| P0-07 | HTTP 七种方法 | 参数化 7 方法全部命中 | 通过 |
| P0-08 | 路径/查询/Header/Body 匹配 | 路径变量、错误 JSONPath（4 种）、关键字 | 通过 |
| P0-09 | 状态码/Header/动态模板 | 模板变量缺失降级、路径参数渲染 | 通过 |
| P0-10 | 异常注入 | 固定延迟、5xx、timeout（504/X-Mock-Fault） | 通过（见 R3） |
| P0-11/12 | WS 消息匹配/回显/定时推送/心跳 | 畸形消息、10 并发连接、定时推送 | 通过 |
| P0-13 | TCP 三种拆包 | 分片/粘包/小端长度前缀 | 通过（D1 已关闭） |
| P0-14 | TCP 文本/HEX 双模式 | 非法 HEX 应答与非法 HEX 前缀 | 通过（见 R4） |
| P0-15 | SOAP 1.1/1.2 双路由 | 1.1/1.2 Fault、路由优先级 | 通过（D2 已关闭） |
| P0-16 | WSDL/Fault | 原有 zeep 用例 + 畸形 XML Fault | 通过（D3 已关闭） |
| P0-17/18 | Dubbo 头/Hessian/三级匹配 | 独立编解码往返、非法头拒绝、原有模拟字节流 | 通过 |
| P0-19/20 | MySQL 协议仿真/CRUD | 原有 pymysql 用例 + 语句层边界 | 通过（D4/D5 已关闭，见 R5） |
| P1-01/02/04/05/06/09 | 试算/回放/场景序列/事务/会话/统计 | dry-run、sequence 用尽、事务语句、stats | 通过 |

### 2.2 QA 新增用例（44 项）

**HTTP（15 项）**：未命中 404 + 未命中日志；4 类错误/不存在 JSONPath 不产生 500；模板变量缺失渲染为空；固定延迟 200ms 可观测；5xx 注入覆盖规则里的 200；sequence 第 1/2 次不同响应、第 3 次重复末场景；GET/POST/PUT/DELETE/PATCH/HEAD/OPTIONS 七方法参数化；热更新链路请求验证。

**TCP（7 项）**：定长分片拼帧 + 一次写两帧；分隔符半报文不提前应答 + 一次写两条；长度前缀大端分片、大端一次写两帧、小端；非法 HEX 应答不崩溃且连接可复用；非法 HEX 前缀视为不匹配。

**SOAP（4 项）**：SOAPAction 与 Body 首元素冲突的优先级；畸形 XML 返回 1.1 Fault 含解析错误；SOAP 1.2 未命中返回 `soap:Sender`；畸形 XML + 兜底规则仍返回 Fault。

**WebSocket（3 项）**：非法 UTF-8/空串/非 JSON 消息均 404 且连接存活；10 连接并发不串扰；定时推送多帧。

**Dubbo（2 项）**：16 字节头 + Hessian2 请求/响应体往返；非法魔数/截断头明确报错。

**MySQL（4 项）**：错误 SQL 报错；未知表 SELECT 报错；事务/管理语句不报错；SELECT WHERE/COUNT/ORDER/LIMIT + CRUD 影响行数。

**Web API（12 项）**：规则参数校验（protocol/name/enabled 参数化）；非法 matcher/action 类型带字段路径；规则 CRUD + 运行中热更新；YAML 语法错误报行号且不入库；YAML 混合导入原子性；YAML 按协议/标签筛选导出；日志筛选与分页边界；日志详情不存在 ID 报错；**`effective_limit`/`effective_offset` 字段专项（第二轮新增）**。

---

## 三、缺陷清单及关闭状态

| ID | 严重度 | 模块/文件 | 现象与期望 | 修复与回归 |
|---|---|---|---|---|
| D1 | High | `app/engines/tcp_engine.py` | 长度前缀模式一次收到两帧只处理第一帧，第二帧滞留 buffer 导致客户端超时；期望全部拆出 | 已改为 `while` 循环拆出所有完整帧；`test_qa_tcp_length_prefix_two_frames_in_one_write` 通过，**已关闭** |
| D2 | Medium | `app/engines/soap_engine.py` | SOAPAction 存在时仍让 Body 首元素规则按 priority 胜出；期望 SOAPAction 优先 | 已改为两阶段路由，SOAPAction 非空先匹配 soap_action 规则并忽略 Body 条件，未命中再回退；用例通过，**已关闭** |
| D3 | Medium | `app/engines/soap_engine.py` | 存在 `matchers=[]` 兜底规则时畸形 XML 被正常响应吞掉；期望一律 500 + Fault | `parse_error` 非空时提前返回 Fault；用例通过，**已关闭** |
| D4 | Medium | `app/engines/mysql_schema.py` | `SELCT ...` 等未知语句返回 OK；期望 MySQL 1064 语义错误 | 未识别语句头返回 `QueryResult.err`；用例通过，**已关闭** |
| D5 | Medium | `app/engines/mysql_schema.py` | `SELECT * FROM no_such_table` 返回空结果无错误（与 `_describe()` 不一致）；期望 1146 语义 | `_select` 未知表返回 `QueryResult.err`，新增 `error_code` 并在两种协议适配层处理；用例通过，**已关闭** |
| D6 | Low | `app/api/logs_api.py` / `app/core/logger.py` | 分页元数据与裁剪结果不一致，`limit=0` 被 `or 100` 变成 100 | 新增 `effective_limit`/`effective_offset` 回显实际值，`limit=0` 返回空页、负 offset 归 0；专项用例通过，**已关闭** |

第 1 轮缺陷 5/5 关闭，附加元数据问题 1/1 关闭；第 2 轮无新增缺陷、无回归。

---

## 四、遗留风险与观察（非阻断）

| ID | 风险 | 说明 |
|---|---|---|
| R1 | CLI 进程级起停未独立验证 | 已用 `--help` 核对 `--all/--only/--port-config/--config/--host` 参数面；未真实起进程测试，停止依靠 Ctrl-C 优雅退出，依据工程师冒烟结论 |
| R2 | Web 前端页面未做浏览器走查 | REST 接口已独立验证，但页面交互（抽屉表单、明暗主题、总览卡片）未做 UI 验收 |
| R3 | HTTP timeout 注入语义 | 实现为 sleep 后返回 504，而非严格“不响应”；客户端超时仍可验证重试逻辑，符合实际联调用途 |
| R4 | TCP HEX 非法输入降级 | 非法 HEX 应答值退化为字面 UTF-8 字节、非法 HEX 前缀视为不匹配；不崩溃但无显式告警日志 |
| R5 | MySQL 认证与 Java 客户端 | Mock 接受任意用户名/密码（符合伪装服务定位），不可用于鉴权测试；Dubbo Java 客户端字节级兼容性依赖工程师冒烟，QA 仅做协议层往返验证 |
| R6 | pytest 临时目录权限 | 复用已存在的 `--basetemp` 目录会触发沙箱删除拒绝；使用全新目录即可，与被测代码无关 |
| R7 | pytest 环境依赖 | PATH 上的 Python 3.13.14 缺 lxml，必须使用指定 venv 执行测试 |

---

## 五、最终结论

**PASS。** 原有 25 项 + QA 独立边界 44 项共 69 项测试全部通过，通过率 100%；首轮发现的 5 个源码缺陷与 1 项分页元数据问题均已修复并通过针对性回归。P0 需求功能面覆盖完整，异常路径行为符合 PRD/架构约定。剩余风险均为非阻断项（UI 走查、真实进程起停、Java 客户端字节级兼容、Mock 鉴权语义），不影响本轮交付验收。
