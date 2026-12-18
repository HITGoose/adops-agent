# AdOps 广告合规投放前审核系统 — 最终项目封板报告

> **封板状态**：已完成四步全链路工程改造、双代评测（阶段 A 演示库 + 阶段 B 真实 870 条法规库双路修复复测）、独立 10 万级合成向量存储选型压测、本地 10–20 并发与故障注入验证，以及 **MCP / Agent / API 三套全量回归** 与 **7 服务健康验收**。
> **封板日期**：2026-12-08
> **口径铁律**：严格区分模型来源（DeepSeek `deepseek-chat` vs 本地 `qwen2.5-7b-ctx4k`）、严格区分数据集代际（`adops-gold-v1` 演示库 vs `adops-gold-v2` 870 条真实法规库）、严格区分合成存储压测（10 万条）与业务语料规模（870 条），**不混写、不外推生产 QPS、不隐瞒短板**。

---

## 一、核心工程演进摘要（Step 1 – Step 4）

1. **Step 1 · Checker 三级漏斗 + 无状态人工交接 + 全链路可观测审计**
   - 移除 `InMemorySaver` 与进程内 `interrupt` 挂起，改为转人工即落 MySQL 工单并正常结束流程，API/Worker 彻底无状态化；
   - 重构为 **L1 规则硬红线快筛 → L2 模型语义裁决（含 `NO_APPLICABLE_EVIDENCE` 出口）→ L3 确定性引用与原句核验 Verifier**，删掉旧版“规则覆盖 LLM 裁决”与“共现双字词阈值”；
   - `audit_log` 新增 JSON `details` 字段持久化全部模型原始 JSON 与 Verifier 具体拦截原因；评测脚本补齐 3×3 混淆矩阵与全套风控指标。
2. **Step 2 · 原生标量过滤 + 去全表拉内存 + 标准 RRF + 独立 10 万级选型压测**
   - `pgvector 0.8.7`（`hnsw.iterative_scan=relaxed_order`）与 `Milvus 3.0.7`（`category` Partition Key + `HNSW` + `STL_SORT` / `INVERTED`）统一接入原生标量过滤，彻底删除 `id in [...]` 拼串；
   - 删除 `search.py:eligible_chunks()` 全表拉内存，改为 MySQL SQL 过滤 BM25 与向量两路各取 Top-20、仅对 `<=40` 条候选轻字段回表（不拉 `Policy.source_text`）、融合改标准 **RRF（`k=60`）**；
   - 独立完成 10 万级 512 维合成向量选型压测（pgvector vs Milvus）及 CPU Cross-Encoder（`bge-reranker-base`）耗时评估。
3. **Step 3 · 870 条真实中国法规语料 + `adops-gold-v2`（120 条）+ 双路加权 RRF 与切句修复**
   - 采集清洗 **23 份国家法规与市场监管总局执法指南（870 条去重条款，9 大类目，每条可溯源至文件/版本/条款号/SHA-256/字符偏移）**，新增跨行业 `general` 通用法联合过滤（`category IN (cat, 'general')`）；
   - 构建 **120 条无条款编号泄漏的自然口语金标 `adops-gold-v2`**（30 通过 / 30 拒绝 / 30 需修改 / 30 超纲含 8 条高难度近法务非广告边界）；
   - 基于首轮暴露的两项工程坑完成精准修复：**双路加权 RRF**（原句主路 `w=1.0` + Planner 改写扩展副路 `w=0.5`，数学保证永不挤出主路 Top-5，Recall@5 `+22.22 pp`）与 **中文右引号切句正则 Bug 修复**（Verifier 切句误杀 `7 → 0` 次，明确违规召回 `+13.33 pp`）。
4. **Step 4 · 本地 10–20 并发、限流、降级与 MCP 握手验证 + 全量三套回归封板**
   - 无 Mock 实测写接口 16 并发幂等防重与 422 篡改拦截、Redis 20 并发 429 限流、`docker pause` 真实向量超时降级 BM25（10/10 HTTP 200 + 服务端日志一一对应）、以及单次 MCP 握手额外耗时（P50 `31.04 ms`）。

---

## 二、全阶段核心指标汇总表（阶段 A + 阶段 B 修复前后）

> **定稿主口径（Headline）**：真实 870 条法规语料 + `adops-gold-v2`（120 条）以修复后的 **`stage-b-online-dualrrf`（DeepSeek `deepseek-chat`）** 为准，并始终与本地 7B 对照轮次及阶段 A 消融结果分开归档呈现。所有 Recall@5 与引用准确率均由官方 **Ragas 0.4.1** 评分。

| 阶段与版本 | 语料规模 / 金标集 | 主模型（小模型均为本地 `adops-planner:0.5b`） | 检索 Recall@5 | 检索 Top-1 | 引用准确率 (Ragas) | Checker 准确率 | **最终核验准确率（域内）** | **明确违规召回（拒绝组）** | 漏放行率 / 误杀率 | 无证据输出（超纲 30） | P50 / **P95 延迟** | 平均 Token |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Phase 8 基线** | 18 条演示 / `v1` (150) | 无 LLM（BM25 + 规则） | 33.33% | — | 100.00% (37) | 22.50% | 22.50% | 5.00% (2/40) | 0.00% / 0.00% | 0/30 | 2.3 / 3.6 ms | 0 |
| **Phase 8 旧版** | 18 条演示 / `v1` (150) | 本地 `qwen2.5:7b`（旧规则覆盖） | 92.50% | — | 93.41% (91) | 46.67% | 45.00% | 22.50% (9/40) | 0.00% / 0.00% | 0/30 | 1,461 / 2,413 ms | 466.1 |
| **阶段 A · Round 1** (`stage-a-local`) | 18 条演示 / `v1` (150) | 本地 `qwen2.5-7b-ctx4k`（新三级漏斗） | 92.50% | *(直连 93.33%)* | 95.09% (112) | 83.33% | **82.50%** | 97.50% (39/40) | 0.00% / 0.00% | **0/30** | 2,733 / 7,076 ms | 722.1 |
| **阶段 A · Round 2** (`stage-a-online`) | 18 条演示 / `v1` (150) | DeepSeek `deepseek-chat` | 92.50% | *(直连 93.33%)* | 96.52% (115) | 93.33% | **93.33%** | **100.00% (40/40)** | **0.00% / 0.00%** | **0/30** | 1,623 / 2,725 ms | 1,016.3 |
| **阶段 B · 首轮在线** (`stage-b-online`) | 870 条真实 / `v2` (120) | DeepSeek `deepseek-chat`（修复前） | 70.00% | 48.89% | 76.28% (78) | 80.00% | 76.67% | 80.00% (24/30) | 0.00% / 0.00% | 0/30 | 1,627 / 3,042 ms | 1,620.6 |
| **阶段 B · 首轮本地** (`stage-b-local`) | 870 条真实 / `v2` (120) | 本地 `qwen2.5-7b-ctx4k`（修复前） | 68.89% | 48.89% | 60.59% (85) | 88.89% | 87.78% *(含 23 条错引蒙对)* | 90.00% (27/30) | 0.00% / 0.00% | 0/30 | 3,001 / 5,170 ms | 1,330.1 |
| **阶段 B · 定稿在线** (`stage-b-online-dualrrf`) | **870 条真实 / `v2` (120)** | **DeepSeek `deepseek-chat`（双路 RRF + 切句修复）** | **92.22%** (83/90) | **62.22%** *(直连 71.11%)* | **91.38%** (87) | **87.78%** (79/90) | **87.78%** (79/90) | **93.33% (28/30)** | **0.00% / 0.00%** | **0/30** | **1,520 / 2,238 ms** | **1,725.5** |
| **阶段 B · 复测本地** (`stage-b-local-dualrrf`) | 870 条真实 / `v2` (120) | 本地 `qwen2.5-7b-ctx4k`（双路 RRF + 切句修复） | **92.22%** (83/90) | **63.33%** | 73.84% (86) | 86.67% (78/90) | **85.56%** (77/90) | 90.00% (27/30) | 0.00% / 0.00% | **0/30** | 3,361 / 4,938 ms | 1,451.7 |

### 阶段 B 修复前后关键跃升速览（`stage-b-online` → `stage-b-online-dualrrf`）

- **全链路 Recall@5**：`70.00%` → **`92.22%`（+22.22 pp）**（0/83 条主路命中被 Planner 副路挤出）
- **全链路 Top-1**：`48.89%` → **`62.22%`（+13.33 pp）**，MRR@5：`0.5741` → **`0.7461`**
- **明确违规召回率**：`80.00% (24/30)` → **`93.33% (28/30)`（+13.33 pp）**，仅剩 2 条纯黑话样本因 `NO_EVIDENCE` 安全转人工，**0% 漏放行**
- **Ragas 引用准确率**：`76.28%` → **`91.38%`（+15.10 pp）**，且检索命中子集内 **83/83 (100%)** 命中金标条款、**0/87 (0.00%)** 原文伪造引用
- **域内最终核验准确率**：`76.67%` → **`87.78%`（+11.11 pp）**（通过 `29/30`、拒绝 `28/30`、需修改 `22/30`）
- **端到端 P95 延迟**：`3,042.14 ms` → **`2,238.28 ms`（-803.86 ms）**（消除 7 次 Verifier 切句误杀重试）
- **四大风控硬红线全零**：违规漏放行 `0/30`、合规误杀 `0/30`、合规误拦 `0/30`、伪造引用 `0/87`、超纲无证据输出 **`0/30`**（含 **8/8** 近法务超纲全部由 L2 `NO_APPLICABLE_EVIDENCE` 精准拦下）

---

## 三、配套专项工程验证摘要

### 1. 独立 10 万级合成向量存储选型压测（严格与业务语料隔离）

详见 [vector-storage-benchmark-100k.md](vector-storage-benchmark-100k.md)（100,000 × 512d 合成向量，16 并发，本地 WSL2 容器同网段）：
- **默认采用 `pgvector 0.8.7`**：10 万条写入+建索引快 4.7 倍（`40 s` vs `190 s`），7.64% 主过滤选择率下 Recall@5 `98.4%–99.4%`、单查 P95 `4.16–4.71 ms`、16 并发 `758–923 QPS`；
- **保留并实装 `Milvus 3.0.7` 原生标量过滤**：在 1.54% 高选择率复合过滤下，pgvector 放弃 HNSW 退化为 B-Tree + 暴力 Sort（P95 涨至 `8.72–9.35 ms`），而 Milvus 依托 `category` Partition Key + `STL_SORT` / `INVERTED` 索引将单查 P95 稳定在 **`4.85 ms`（比 PG 快 44.4%）**，具备百万级平滑扩容路径。

### 2. 第 4 步本地 10–20 并发、故障注入与 MCP 握手实测（不外推生产 QPS）

详见 [step4-concurrency-report.md](step4-concurrency-report.md) 与 [step4-concurrency-evidence.log](step4-concurrency-evidence.log)：
- **写接口幂等防重**：`POST /api/v1/policy/ask` 16 并发同键竞争 `200 × 1 / 503 × 15`、16 并发重放 `200 × 16`（一致 `session_id`）、10 并发篡改 payload `422 × 10`，MySQL 严格仅落库 `1` 条 `api_request` 与 `1` 条 `session_record`；
- **Redis 限流 429**：20 并发突刺 150 次（上限 `120/min`）精准返回 **`200 × 120` + `429 × 30`**，Redis 实时计数 `150`、TTL `119 s`；
- **向量超时降级 BM25**：`docker pause adops-stage-b-pgvector-1` 真实冻结向量库后，10 并发请求 **10/10 HTTP 200** 且全部返回有效 BM25 法规证据，服务端日志 10/10 对应记录（4 条 `timeout` ~805 ms + 6 条 4 槽位舱壁 `vector_busy` ~13 ms），`unpause` 后自动恢复；
- **单次 MCP 握手额外耗时**：`init + teardown` 实测 **P50 `31.04 ms` / Mean `30.30 ms` / P95 `36.45 ms`**（占单次工具调用均耗时 `83.10 ms` 的 36.5%，仅占完整 LLM 审核 P95 的 ~1.4%；16 并发下 `fresh call_tool` P95 升至 `972.99 ms`）。

### 3. 封板全量三套回归与 7 服务健康验收

完整输出见 [final-regression-evidence.log](final-regression-evidence.log)，在重建封板镜像后的 `adops-phase0` 上执行：
- **MCP 全量回归**（`backend/tests/mcp_regression.py`）：**PASS**（401 匿名拒绝、4 工具 JSON Schema、参数校验、无证据阻断、3× 幂等 1 行、跨租户与角色越权 403）
- **Agent 全量回归**（`backend/tests/agent_regression.py`）：**PASS**（L1 快筛、L2 口语违禁、L2 边界重试、无证据转人工、Verifier 单次重试与持续拦截拒出、无状态工单交接）
- **API 全量回归**（`backend/tests/api_regression.py`）：**PASS**（5 角色 RBAC、SSE 帧序、幂等重放与 422 篡改、政策版本双步发布、人工工单流转、审计追踪、跨租户隔离、批量 202）
- **7 个 Compose 服务全部健康**：`adops-phase0-api-1`、`adops-phase0-worker-1`、`adops-phase0-mcp_server-1`、`adops-phase0-frontend-1`、`adops-phase0-mysql-1`、`adops-phase0-pgvector-1`、`adops-phase0-redis-1` 均为 `Up (healthy)`。

---

## 四、已知真实边界（封板不隐藏）

1. **L1 硬红线在真实法条上命中率为 0/90**：`redline_hit` 依赖演示政策的 `"禁止…例如…"` 模板，不匹配国家正式法规 `"不得有下列情形：（一）…"` 的立法句式，导致真实语料全走 L2（均耗 1,726 Token）；生产降本需改为结构化法定硬红线词表/规则库。
2. **Cross-Encoder 暂未开启**：CPU 上 `bge-reranker-base` 精排 Top-20 增耗 `+1,097 ms P95` + `1.1 GB` 内存，而当前 Top-5 命中后 DeepSeek 引用命中率已达 `100% (83/83)`；需等语料扩至数千/万级或配备 GPU 推理节点后再引入。
3. **`需修改 → 拒绝` 偏保守（8/30）**：真实法条措辞多为强制“应当/查处”，模型倾向从严驳回而非建议补标；业务放宽需显式拆分“可补披露缺项”与“不可整改禁令”。
4. **未覆盖项声明**：独立审核员人工一致率、生产多机高并发压测、多模态图片/视频 OCR 审核及 MCP 连接池复用尚未实施，均如实列为下一阶段演进项。

---

## 五、全套封板归档索引

- **最终封板报告**：[final-seal-report.md](final-seal-report.md)
- **阶段 A 消融报告与明细**：[stage-a-report.md](stage-a-report.md) · [stage-a-local-runs.json](stage-a-local-runs.json) · [stage-a-online-runs.json](stage-a-online-runs.json)
- **第 2 步检索改造与 10 万级合成压测报告**：[step2-retrieval-report.md](step2-retrieval-report.md) · [vector-storage-benchmark-100k.md](vector-storage-benchmark-100k.md)
- **阶段 B 真实语料报告、溯源清单与四轮明细**：[stage-b-report.md](stage-b-report.md) · [sources.json](../policies_real/sources.json) · [adops-gold-v2.jsonl](adops-gold-v2.jsonl) · [stage-b-online-dualrrf-runs.json](stage-b-online-dualrrf-runs.json) · [stage-b-local-dualrrf-runs.json](stage-b-local-dualrrf-runs.json) · [stage-b-online-runs.json](stage-b-online-runs.json) · [stage-b-local-runs.json](stage-b-local-runs.json)
- **第 4 步并发与回归日志证据**：[step4-concurrency-report.md](step4-concurrency-report.md) · [step4-concurrency-results.json](step4-concurrency-results.json) · [step4-concurrency-evidence.log](step4-concurrency-evidence.log) · [final-regression-evidence.log](final-regression-evidence.log)
