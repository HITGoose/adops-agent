# AdOps 第 2 步改造验收报告：原生标量过滤、去全表拉内存、标准 RRF、5 条漏召复查与 Cross-Encoder 评估

---

## 一、核心代码改造清单

1. **向量存储原生标量过滤（彻底删掉 `id in [...]` 拼串）**：
   - [vector.sql](../../backend/app/models/migrations/vector.sql) & [vector_store.py](../../backend/app/models/vector_store.py)：`pgvector` 与 `Milvus 3.0.7` 统一增加标量字段 `category`、`effective_from`（`YYYYMMDD` 整型）、`effective_to`（`99991231` 哨兵表示长期有效）、`policy_version`；
   - `PgvectorStore` 改为 `WHERE effective_from <= :as_of AND effective_to > :as_of [AND category = :cat]` + `SET LOCAL hnsw.iterative_scan = relaxed_order`；
   - `MilvusStore` 改为 `category` 设 `isPartitionKey=True`、`embedding` 建 `HNSW(M=16, efConstruction=128)`、`effective_from/to` 建 `STL_SORT`、`policy_version` 建 `INVERTED`，查询走原生 `filter` 表达式；
   - [policy_index.py](../../backend/app/models/policy_index.py) & [ingest.py](../../scripts/ingest.py)：入库与版本发布关闭旧版 `effective_to` 时同步更新向量库标量字段。
   - **实测验证（Milvus 3.0.7 + pgvector 0.8.7）**：同一套口语查询在 `as_of=2026-12-08` 仅命中 `EDU-01 v2`（`0.5383`），在 `as_of=2026-11-15` 仅命中历史 `EDU-01 v1`（`0.5383`），跨类目 `retail` 零串味，超纲查询返回 `NO_EVIDENCE`。
2. **`search.py` 彻底删掉 `eligible_chunks()` 全表拉内存，改两路 Top-K + 候选回表 + 标准 RRF**：
   - [search.py](../../backend/app/services/rag/search.py)：
     - **BM25 路**：SQL 聚合取有效条款数与均值 + SQL 过滤 `policy_chunk_term JOIN policy_chunk JOIN policy` 只查轻字段取 Top-20（绝不拉 `Policy.source_text` LONGTEXT）；同时修补长句中文 bigram 稀释 `term_coverage` 分母的问题（支持 `coverage >= 0.30` 或 `matched_terms >= 3` 且 `bm25 >= 1.5`）；
     - **向量路**：有界线程池并发直接调用原生标量过滤 Top-20，保持超时自动降级 BM25 机制；
     - **回表取原文**：仅对两路合并后的 `<= 40` 条候选执行一次轻字段回表（仍不查 `Policy.source_text`）；
     - **融合排序**：改用标准 **RRF（`k=60`）**，精确条款号匹配保留明确优先权。
   - [flow.py](../../backend/app/services/agent/flow.py)：对齐 RRF 分值口径的 `top1_passes_threshold`；`evidence_check` 首轮改写词未命中时，优先零成本回退原始素材文本重检，修复 0.5B Planner 改写劣化导致的漏召。

---

## 二、阶段 A 遗留的 5 条检索漏召逐条复查（切分 vs 召回 vs 排序）

复查结果：**0 条是切分问题，0 条是排序问题**（5 条用原始素材直接检索时，金标条款全部排在 **Rank #1**），**5/5 全部是召回阶段问题**。

| 样本 ID | 金标条款 | 原始素材直查得分（金标） | 阶段 A Planner 实际输出 | 根因分类与具体定位 | 本步改造后结果 |
| --- | --- | --- | --- | --- | --- |
| `adops-gold-v1-016` | `BEAUTY-02` | `bm25=3.616 (cov=0.267)`, `vec=0.5375` | 重复堆砌前缀长串（`包装规格,包装,30毫升,包装规格标注,...`），两轮均劣化，将 `vec` 稀释至 `0.4951 / 0.4936 < 0.50` | **召回问题**：0.5B Planner 改写劣化 + 重检兜底未强制回退原始素材文本 | **已修复召回**（`['bm25', 'vector']`，Rank #1） |
| `adops-gold-v1-031` | `RETAIL-02` | `bm25=4.392 (cov=0.211, 命中4词)`, `vec=0.4695` | `蓝色水杯`（丢失“实际支付/结算”合规词）；回退原句后虽命中 4 个核心词且 BM25 断层第 1，但 19 个中文 bigram 碎片把 `cov` 稀释至 `0.211 < 0.30` | **召回问题**：Planner 丢合规词 + 长句 bigram 稀释 `term_coverage` 分母误杀高分 BM25 | **已修复召回**（`['bm25']`，Rank #1） |
| `adops-gold-v1-034` | `RETAIL-02` | `bm25=1.702 (cov=0.167, 命中3词)`, `vec=0.4672` | `绿色雨伞`；回退原句后命中 3 个核心词且 `bm25=1.702 >= 1.5`，被 18 个 bigram 稀释 `cov=0.167 < 0.30` 误杀 | **召回问题**：同 `031`（Planner 丢合规词 + `coverage` 硬阈值误杀长句 BM25） | **已修复召回**（`['bm25']`，Rank #1） |
| `adops-gold-v1-037` | `RETAIL-02` | `bm25=0.000`, `vec=0.4962`（Rank #1，二名 `0.4271`） | `儿童尺码,成人尺码,结算`（`vec=0.4263`）；原句用词“尺码/标价/结算/同价”与条款“规格/售价/实际支付价格”零字面重叠，向量分 `0.4962` 贴着 `0.50` 边缘被切掉 | **召回问题**：纯同义改写导致 BM25=0，且 `bge-small-zh-v1.5` 相似度距 `0.50` 差 `0.0038` | **如实保留漏召**（严守不为了追单条金标下调 `0.50` 阈值的纪律） |
| `adops-gold-v1-096` | `BEAUTY-02` | `bm25=5.560 (cov=0.192, 命中5词)`, `vec=0.4125` | `质地`（过度压缩仅剩 1 词）；回退原句后命中 5 词、`bm25=5.560` 压倒性第 1，被 26 个 bigram 稀释 `cov=0.192 < 0.30` 误杀 | **召回问题**：同 `031/034`（Planner 过度压缩 + `coverage` 误杀高分长句 BM25） | **已修复召回**（`['bm25']`，Rank #1） |

**全量 150 条直接检索验证（原演示语料 + `adops-gold-v1`）**：
- 域内 120 条 **Recall@5：98.33%（118/120）**，Top-1 命中 **112/120（93.33%）**；
- 超纲 30 条误召：**0/30（0.00%）**（30 条超纲最大向量分为 `0.4357`，BM25 最多仅偶然命中 1 词，全部被双门槛安全拦截）；
- 检索延迟：**P50 `9.60 ms` / P95 `12.84 ms`**；
- MCP、Agent、API 三套端到端回归全部退出 0 通过。

---

## 三、Cross-Encoder 精排耗时实测与取舍决策

在 `adops-phase0-api-1` 容器内使用 `fastembed`（ONNX Runtime CPU，`threads=2`）实测中文主流精排模型 **`BAAI/bge-reranker-base`**（每组预热后连续跑 25 轮）：

| 精排候选数 `n_docs` | P50 耗时 | P95 耗时 | 最大耗时 | 相对当前检索 P95（12.84 ms）增幅 |
| --- | ---: | ---: | ---: | ---: |
| `n = 5` | 265.6 ms | **285.3 ms** | 285.7 ms | +22.2x |
| `n = 10` | 523.0 ms | **545.9 ms** | 562.1 ms | +42.5x |
| `n = 20` | 1,067.1 ms | **1,096.9 ms** | 1,130.5 ms | +85.4x（单独即击穿 `RAG_TIMEOUT_MS=800ms` 预算） |

- **资源开销**：`BAAI/bge-reranker-base` ONNX 权重占 **1.1 GB** 磁盘/常驻内存；若直接嵌入 `api`、`worker`、`mcp_server` 三个容器，额外增加约 **3.3 GB** 内存占用。
- **工程决策（暂不启用，保持标准 RRF）**：
  1. 当前容器 CPU 环境下，Top-20 精排 P95 增幅 `+1,097 ms` 直接突破 800 ms 检索超时预算，即便是 Top-10 也会把检索 P95 从 `12.84 ms` 拖到 `~560 ms` 并显著拖慢 L1 快筛（`~400 ms`）；
  2. 当前 RRF（`< 1 ms`、零额外内存）已实现 `98.33%` Recall@5 与 `93.33%` Top-1 命中率，排序层不是当前瓶颈；
  3. **演进触发条件明确**：待第 3 步切入 600–900 条真实法规与处罚案例后，若 RRF 在真实语料上出现明显 Top-5 排序精度退化，再以**独立 GPU 或 INT8 量化精排微服务**形式按需接入，而非同步塞入 CPU 业务容器。

---

## 四、独立 10 万级向量存储选型压测

完整压测设计与数据见独立报告：[vector-storage-benchmark-100k.md](vector-storage-benchmark-100k.md)（严格标注为 10 万级合成压测集，与业务语料完全隔离）。
