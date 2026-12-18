# 10 万级合成向量存储选型压测报告（pgvector 0.8.7 vs Milvus 3.0.7）

> **数据集声明（严格与业务语料隔离）**：本报告使用的 **100,000 条 512 维向量为独立合成压测集**（`seed=42`，256 主题簇高斯混合，单位归一化噪声以模拟真实中文句向量簇分布），仅用于向量存储引擎与 HNSW / 标量过滤架构选型评估，**绝非 AdOps 业务政策语料规模**。业务政策检索与合规评测见独立报告。

---

## 一、压测环境与数据集构造

- **本机环境**：Windows Docker Desktop（Linux 引擎），容器同网段（`adops-phase0_default`），应用侧 16 并发线程池；
- **对比引擎**：
  - **pgvector 0.8.7**（`pgvector/pgvector:pg17`，连接池 `pool_size=24, max_overflow=8`，HNSW `m=16, ef_construction=64` + 复合 B-Tree 标量索引）；
  - **Milvus v3.0.7**（`adops-milvus-image:v3.0.7` Standalone + 嵌入式 etcd，REST v2 接口，`httpx` 连接池 `32`，`category` 设 Partition Key，`effective_from/to` 建 `STL_SORT` 索引，`policy_version` 建 `INVERTED` 索引；插入后显式 `collections/flush`、等待 `indexedRows == 100000` 并通过 `Strong` 一致性 `count(*)=100000` 校验）。
- **合成规模与标量分布**：`100,000` 条 512 维归一化向量、`200` 条独立查询向量、Top-10 暴力精确余弦真值（Ground Truth）：
  - **场景 A（60.04% 选择率，60,040 条）**：全量有效政策（`effective_from <= 20261208 AND effective_to > 20261208`）；
  - **场景 B（7.64% 选择率，7,643 条）**：单类目有效政策（`category == 'education'` + 有效日期，对应 AdOps 主查询路径）；
  - **场景 C（1.54% 选择率，1,544 条）**：高选择率复合过滤（单类目 + 有效日期 + `policy_version == 'v3'`）。
- **原始数据导出**：[vector-storage-benchmark-100k.json](vector-storage-benchmark-100k.json) · 压测脚本：[benchmark_vectors.py](../../scripts/benchmark_vectors.py)。

---

## 二、写入与索引构建成本对照（100,000 × 512d）

| 引擎与索引参数 | 10 万条写入耗时 | 建索引与加载耗时 | 存储占用 |
| --- | ---: | ---: | --- |
| **pgvector 0.8.7**（COPY + HNSW `m=16, efc=64` + B-Tree） | **9.65 s** | **30.05 s** | 表+索引 `536.18 MB`（索引 `263.97 MB`） |
| **Milvus 3.0.7**（REST 批量写入 + HNSW `M=16, efc=128` + 标量索引） | 35.53 s | 154.80 s | Standalone 嵌入式段+索引 |
| **Milvus 3.0.7**（REST 批量写入 + HNSW `M=32, efc=200` + 标量索引） | 36.66 s | 155.25 s | Standalone 嵌入式段+索引 |

---

## 三、检索召回、延迟与 16 并发 QPS 实测对照

### 场景 A：60.04% 选择率（60,040 条有效政策）

| 引擎与参数 | Recall@5 | Recall@10 | 串行 P50 | 串行 P95 | 16 并发 QPS | 16 并发 P95 | 执行计划 / 备注 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| pgvector · `m16/efc64/ef40` + `iterative_scan` | 98.90% | 98.95% | **2.51 ms** | **3.56 ms** | **749.4** | 46.12 ms | HNSW Index Scan |
| pgvector · `m16/efc64/ef100` + `iterative_scan` | **100.00%** | **100.00%** | 2.61 ms | 3.76 ms | 680.1 | **34.66 ms** | HNSW Index Scan |
| Milvus · `M16/efc128/ef64` | 99.90% | 99.80% | 4.72 ms | 5.74 ms | 548.1 | 47.55 ms | 跨全部分区 + REST 开销 |
| Milvus · `M16/efc128/ef128` | 99.90% | 99.80% | 4.52 ms | 5.35 ms | 473.7 | 51.93 ms | 跨全部分区 |
| Milvus · `M32/efc200/ef128` | **100.00%** | **100.00%** | 5.40 ms | 6.94 ms | 318.5 | 79.58 ms | 高 M 值并发吞吐下降 42% |

### 场景 B：7.64% 选择率（7,643 条，单类目 + 生效期，AdOps 主路径）

| 引擎与参数 | Recall@5 | Recall@10 | 串行 P50 | 串行 P95 | 16 并发 QPS | 16 并发 P95 | 执行计划 / 备注 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| pgvector · `m16/efc64/ef40` + `iterative_scan` | 98.40% | 98.15% | 3.34 ms | 4.71 ms | **923.4** | **29.06 ms** | HNSW Index Scan |
| pgvector · `m16/efc64/ef100` + `iterative_scan` | 99.40% | 98.75% | **3.05 ms** | **4.16 ms** | 758.5 | 36.36 ms | 优化器切换 B-Tree + Sort |
| Milvus · `M16/efc128/ef64` | 99.30% | 98.20% | 4.20 ms | 5.38 ms | 856.6 | 31.60 ms | 命中 Partition Key 剪枝，QPS +56% |
| Milvus · `M16/efc128/ef128` | 99.60% | 99.50% | 4.10 ms | 4.92 ms | 583.8 | 69.29 ms | 命中 Partition Key 剪枝 |
| Milvus · `M32/efc200/ef128` | **100.00%** | **100.00%** | 5.36 ms | 6.23 ms | 630.9 | 45.19 ms | 最高召回 |

### 场景 C：1.54% 高选择率（1,544 条，单类目 + 生效期 + `v3` 版本）

| 引擎与参数 | Recall@5 | Recall@10 | 串行 P50 | 串行 P95 | 16 并发 QPS | 16 并发 P95 | 执行计划 / 备注 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| pgvector · `m16/efc64/ef40` + `iterative_scan` | **100.00%** | **100.00%** | 7.21 ms | 8.72 ms | **767.8** | **33.86 ms** | 放弃 HNSW，退化为 B-Tree 预过滤 + 暴力 Sort（P95 涨 2.5x） |
| pgvector · `m16/efc64/ef100` + `iterative_scan` | **100.00%** | **100.00%** | 7.59 ms | 9.23 ms | 655.0 | 36.16 ms | 退化为 B-Tree 预过滤 + 暴力 Sort |
| pgvector · `m16/efc64/ef40`（关闭 `iterative_scan`） | **100.00%** | **100.00%** | 7.88 ms | 9.35 ms | 707.9 | 33.45 ms | 同为 B-Tree 预过滤 + 暴力 Sort |
| **Milvus · `M16/efc128/ef64`** | 99.40% | 97.30% | **4.20 ms** | **4.85 ms** | 614.9 | 41.40 ms | **Partition Key + 位图过滤 + HNSW，单查 P95 比 PG 快 44.4%** |
| Milvus · `M16/efc128/ef128` | 99.80% | 99.05% | 5.73 ms | 6.77 ms | 669.6 | 37.97 ms | 召回与延迟均衡 |
| Milvus · `M32/efc200/ef128` | 99.80% | 99.55% | 5.06 ms | 6.74 ms | 589.1 | 42.58 ms | 最高召回 |

---

## 四、实测架构选型结论（不盲吹任一引擎）

1. **为什么 AdOps 默认用 `pgvector 0.8.7`**：在 10 万级及以下规模、常规过滤选择率（7.5%–60%）场景下，pgvector 0.8.7 写入与建索引快 4.7 倍（40s vs 190s）、单查 P95 仅 `3.56–4.71 ms`、16 并发 QPS 达 `749–923`，且无独立分布式集群运维成本，综合性价比最优。
2. **为什么保留并做好 `Milvus 3.0.7` 原生标量过滤接口**：
   - 在高选择率复合过滤（1.54%）下，Postgres `EXPLAIN` 显示其放弃 HNSW 退化为 B-Tree 预过滤 + 暴力 `Sort`（10 万级时 P95 已涨到 `8.72–9.35 ms`，若库扩至百万级、1.5% 子集达 1.5 万条后线性排序延迟将明显恶化）；
   - Milvus 3.0.7 凭借 **`category` Partition Key 物理分区剪枝 + `STL_SORT` / `INVERTED` 标量索引 + 图内位图过滤**，1.54% 高选择率下 P95 稳定在 **`4.85 ms`**（反而低于全表查询），且单类目 7.64% 场景下 16 并发 QPS 从全分区 `548` 跃升至 **`856.6`**，天然支持百万级存算分离水平扩容。
3. **Milvus HNSW 参数选型**：`M=16, efConstruction=128, ef=64~128` 是最优甜点（Recall@5 `99.3%–99.9%`，P95 `4.85–5.74 ms`，16 并发 QPS 最高 `856.6`）；升至 `M=32, efConstruction=200` 仅带来 `<0.7%` Recall@5 增益，却使 60% 场景 16 并发吞吐下降 **42%**，不推荐默认启用。
