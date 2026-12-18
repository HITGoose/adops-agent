# AdOps 第 4 步验证报告：本地 10–20 并发、限流、降级与 MCP 握手耗时实测

> **测试边界与口径声明**
> - **本机单机环境**：Windows 11 + Docker Desktop（WSL2 Linux 引擎），Intel Core Ultra 7 255HX（20 核）、15.4 GB RAM、NVIDIA GeForce RTX 5060 Laptop GPU（8,151 MiB）。
> - **目标集群与语料**：独立运行的 `adops-stage-b` Docker Compose 环境（MySQL 8.4 + pgvector 0.8.7 + Redis 7.4 + MCP Server + FastAPI API），库内为真实入库的 **870 条中国广告合规法规条款**。
> - **无 Mock / 不外推生产 QPS**：所有请求均走真实 HTTP/SSE、真实 MySQL 锁与事务、真实 Redis 滑动分钟计数、真实 `docker pause` 容器级故障注入与真实 FastMCP Streamable HTTP 会话；所有延迟与并发数字**仅代表本地单机 10–20 并发功能与开销实测，不外推为生产吞吐/QPS**。
> - **脚本与原始证据**：[verify_concurrency.py](../../scripts/verify_concurrency.py) · [step4-concurrency-results.json](step4-concurrency-results.json) · [step4-concurrency-evidence.log](step4-concurrency-evidence.log)。

---

## 一、写接口并发幂等防重（16 并发竞争 + 16 并发重放 + 10 并发改 Payload 422）

- **测试接口**：`POST /api/v1/policy/ask`（真实写接口：创建 `api_request` 租约记录 + 写入 `session_record` + 执行 870 条真实法规混合检索并返回 SSE 结论）。
- **幂等键**：`X-Request-ID: idem-83116f10319c4a20`（独立租户 `step4-idem-*`）。

| 验证阶段 | 并发数 | 请求特征 | 实测 HTTP 状态分布 | 数据库与响应核验 | 结果 |
|---|---:|---|---|---|---|
| **1A · 在途并发竞争** | 16 | 同一 `X-Request-ID` + 相同 Payload 同时发起 | **200 × 1，503 × 15** | MySQL `INSERT ... ON DUPLICATE KEY` + `SELECT ... FOR UPDATE` 租约锁生效：严格仅 1 条抢到租约执行，其余 15 条在途冲突返回 `503 SYSTEM_BUSY` | **通过** |
| **1B · 完成后并发重入** | 16 | 同一 `X-Request-ID` + 相同 Payload 并发重放 | **200 × 16** | 16/16 返回完全一致的 `session_id`（`b098f6b4d36d5fc281116983b93c70be`）与 `trace_id`（`0658466a15d040519f103db8cebc3e73`） | **通过** |
| **1C · 同键篡改 Payload** | 10 | 复用同一 `X-Request-ID` + 修改后的不同 Payload | **422 × 10** | 10/10 返回 `422 INVALID_ARGUMENT`（`X-Request-ID 已用于不同的请求内容`），拒绝覆盖与污染 | **通过** |
| **MySQL 最终落库核验** | — | `api_request` & `session_record` 行数核查 | — | `COUNT(api_request) = 1`，`COUNT(session_record) = 1`（**0 条重复落库**） | **通过** |

---

## 二、Redis 限流触发 HTTP 429（20 并发突刺）

- **测试配置**：`API_RATE_PER_MINUTE = 120`（Redis 事务管道 `INCR` + `EXPIRE 120 NX`，按 `sha256(advertiser_id:subject)` + 分钟桶隔离）。
- **测试方式**：使用全新独立租户在单分钟窗口内以 **20 并发**连续发送 **150 次** `GET /api/v1/policy/versions`。

| 指标 | 实测值 |
|---|---|
| 并发度 / 总请求数 | **20 并发** / 150 请求（总墙钟耗时 `647.93 ms`） |
| HTTP 状态码分布 | **HTTP 200 × 120**（精准放行至上限） + **HTTP 429 × 30**（超限全部拦截） |
| 429 实测返回体 | `{"trace_id": "a194c524721c4405b5a762c395f7352c", "policy_version": null, "error": {"code": "SYSTEM_BUSY", "message": "请求过多，请稍后再试"}}` |
| Redis 实时键校验 | 键 `adops:api:rate:e7429720...946:29944926` 实测计数 **`150`**，剩余 TTL **`119 s`** |
| 本地延迟分布（n=150） | P50 `66.65 ms` / Mean `84.46 ms` / P95 `331.72 ms` |

---

## 三、故障注入：向量检索超时自动降级 BM25（10 并发）

- **故障注入方式**：不使用任何 Python Mock，直接对运行中的向量库容器执行 Linux cgroup 级冻结 `docker pause adops-stage-b-pgvector-1`（模拟真实向量库网络黑洞/僵死，TCP 连接静默挂起直至触发 `RAG_TIMEOUT_MS = 800 ms`），随后 `docker unpause` 验证自动恢复。
- **测试请求**：每阶段并发发送 **10 条**覆盖 7 大行业的真实 `POST /api/v1/policy/ask` 检索请求。

| 测试阶段 | 并发数 | HTTP 200 | 返回有效法规证据 | 纯 BM25 降级条数 | 含向量召回条数 | 本地 P50 / P95 延迟 |
|---|---:|---:|---:|---:|---:|---:|
| **3A · 故障前基线（健康）** | 10 | 10/10 | 10/10 | 1/10 *(4 槽位满触发 1 次 `vector_busy`)* | 9/10 | 248.21 / 362.23 ms |
| **3B · `pgvector` 冻结中** | 10 | **10/10** | **10/10** | **10/10**（`vector_score=null`, `routes=["bm25"]`） | **0/10** | 190.25 / **900.29 ms** |
| **3C · `unpause` 恢复后** | 10 | 10/10 | 10/10 | 1/10 *(同基线 4 槽位舱壁保护)* | 9/10 | 173.83 / 217.20 ms |

- **服务端真实降级日志核对（10/10 `trace_id` 全部一一对应，完整摘录见 [step4-concurrency-evidence.log](step4-concurrency-evidence.log)）**：
  - 抢占到 `_slots = BoundedSemaphore(4)` 全部 4 个槽位的请求在 `~805 ms` 精准触发超时降级：
    - `RAG degraded to BM25: reason=timeout trace_id=33aead69b3f749838c62fe2271401c52 latency_ms=806.50`
    - `RAG degraded to BM25: reason=timeout trace_id=d52fcec1d3c148b8957433e85893a031 latency_ms=803.77`
    - `RAG degraded to BM25: reason=timeout trace_id=8523e5a7729544f49676f5db825816b1 latency_ms=805.17`
    - `RAG degraded to BM25: reason=timeout trace_id=3d180a2716914666aa8b838b8794f417 latency_ms=806.99`
  - 其余 6 个在途并发请求命中 4 槽位舱壁保护，未死等 800 ms 而是 **12–16 ms 快速熔断降级 BM25**：
    - `RAG degraded to BM25: reason=vector_busy trace_id=634d71b894b34e8293e51d51ce2b3230 latency_ms=15.86`（共 6 条）
- **坦诚说明的并发观测**：即使在健康态（3A/3C），10 并发突发时也有 1/10 请求命中 4 槽位 `vector_busy` 保护并优雅降级 BM25——这证实了舱壁限流在防止 CPU ONNX 嵌入线程池打满方面确实生效，也说明若后续面向更高检索并发需适度放大 `_slots` 或把嵌入模型抽离为独立推理服务。

---

## 四、单次 MCP 调用握手额外耗时实测（870 条真实法规）

在 `adops-stage-b-api-1` 容器内实测调用同网段 `http://mcp_server:8001/mcp` 的 `search_ad_policy` 工具（模型预热后，串行 **n=30** + **16 并发**），对比进程内直调、复用 MCP 会话、以及当前每次新建连接并执行 `session.initialize()` 的生产路径（[mcp_client.py](../../backend/app/services/mcp_client.py)）：

| 调用路径 | 样本量 / 并发 | Min | **P50** | Mean | **P95** | Max | 说明 |
|---|---:|---:|---:|---:|---:|---:|---|
| **(A) 进程内直调 `search()`** | n=30 串行 | 16.10 ms | **17.67 ms** | 17.95 ms | **21.49 ms** | 23.23 ms | 纯 MySQL BM25 + pgvector + RRF |
| **(B) 复用 MCP `ClientSession` 调用** | n=30 串行 | 37.08 ms | **51.37 ms** | 71.62 ms *(含 1 次 645ms 毛刺)* | **74.84 ms** | 645.37 ms | 仅首次握手 `35.85 ms`，后续免握手；含 HTTP/JSON-RPC/FastMCP/JWT/Redis |
| **(C) 生产路径 `call_tool()`（每次新握手）** | n=30 串行 | 55.73 ms | **81.58 ms** | **83.10 ms** | **101.02 ms** | 106.13 ms | 当前线上实现 |
| ↳ 其中 `init`（建连 + `initialize()`） | n=30 串行 | 18.78 ms | **30.54 ms** | **29.74 ms** | **35.88 ms** | 36.26 ms | 纯 MCP 协议建连与初始化握手 |
| ↳ 其中 `tools/call`（单次工具 RPC） | n=30 串行 | 35.60 ms | **51.30 ms** | **52.80 ms** | **66.65 ms** | 69.15 ms | 与复用会话 P50 (`51.37 ms`) 高度吻合 |
| ↳ 其中 `teardown`（连接关闭） | n=30 串行 | 0.35 ms | **0.54 ms** | 0.57 ms | 0.87 ms | 1.20 ms | 连接拆除开销 |
| **(D) 生产路径 `call_tool()` 16 并发** | **16 并发** | 325.73 ms | **747.33 ms** | 718.86 ms | **972.99 ms** | 972.99 ms | 单进程 `mcp_server` + 4 槽位嵌入竞争 + 每次新握手叠加 |

**实测定量结论**：
- **单次 MCP 握手额外耗时（`init + teardown`）**：**P50 = `31.04 ms`、Mean = `30.30 ms`、P95 = `36.45 ms`**（与 `Fresh P50 - Reused P50 = 30.21 ms` 精确吻合）；
- **占比评估**：握手耗时占单次 `search_ad_policy` 调用均值的 **36.5%**（`30.30 / 83.10 ms`），但在完整 `precheck` 审核链路中仅占 DeepSeek 端到端 P95（`2,238 ms`）的 **~1.4%**——因此前期不强行改造 MCP 连接池是合理的工程取舍；但在 **16 并发**纯检索场景下，`fresh call_tool` P95 升至 **`972.99 ms`**，后续若要支撑高并发纯检索，第一优先级即为 MCP 长连接复用 + `mcp_server` 多进程/嵌入服务解耦。
