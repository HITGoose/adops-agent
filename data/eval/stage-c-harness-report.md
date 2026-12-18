# AdOps 阶段 C 报告：Runtime Harness 与 Eval Harness 工程化升级实测

- **报告日期**：2026-12-17
- **评测集与语料基线**：`adops-gold-v2`（120 条：通过 30 / 需修改 30 / 拒绝 30 / 超纲 `NO_EVIDENCE` 30）+ `adops-stage-b`（23 份现行法规与执法指南、870 条可溯源条款，`pgvector 0.8.7` + MySQL 8.4 + Redis 7.4 + MCP Server）
- **历史封板保护**：阶段 A（`stage-a-*`）、第 2 步（`step2-*`、`vector-storage-benchmark-100k.*`）、阶段 B（`stage-b-*`）、第 4 步（`step4-*`、`final-seal-report.md`）全部原始归档保持只读未改动。

---

## 一、改造目标与源码落地清单

围绕 **`Agent = Model + Runtime Harness + Eval Harness`** 生产范式，解决阶段 B 封板代码中存在的四项核心缺口（无统一预算/超时控制面、`temperature=0` 盲重试无错误回注、动态枚举拼入 `system` 破坏服务端 Prefix KV Cache、评测缺轨迹指标与 CI 阻断门禁）：

| 模块 | 文件路径 | 关键工程改动 |
|---|---|---|
| **1. Runtime Harness 控制面** | `backend/app/services/agent/harness.py`<br>`backend/app/services/agent/state.py` | 新增 `HarnessPolicy`（`max_steps=10`、`max_llm_calls=6`、`max_token_budget=4096`、`wall_deadline_ms=45000`、`max_context_chars=2400`、重试上限与 `HARNESS_DIAGNOSTIC_REPAIR` 消融开关）、节点前置 `check_budget` 预算/超时守卫、剩余超时动态下推 `remaining_timeout_seconds`、11 类确定性 `TerminationReason` 状态机。 |
| **2. 双层诊断回注自修复循环** | `backend/app/services/agent/model.py`<br>`backend/app/services/agent/flow.py` | ① **Schema Repair**：保留失败轮 `assistant` 原始输出 + 注入 Pydantic / `post_validate` 字段级违规诊断（修复连续 `user` 消息角色错乱与盲提示）；② **L3 Verifier Grounding Repair**：`VERIFIER_RETRY` 时向 `generator` 回注 `failed_previous_draft`、`verifier_error_codes`、`repair_instructions`、`allowed_positions` 与 `allowed_citation_chunk_ids`。 |
| **3. Context Harness 与长任务断点续跑** | `backend/app/services/agent/model.py`<br>`backend/app/services/agent/flow.py`<br>`backend/app/tasks/jobs.py` | ① **静态前缀缓存分层**：`json_object` 模式下 `system` 仅拼接 `response_type.model_json_schema(sort_keys=True)` 静态基类契约（100% 字节不变），动态候选 ID 与合法原句列表下沉至 `user` JSON + `post_validate`，提取 `prompt_cache_hit_tokens`；② **句子窗口裁剪 + 快照卸载**：`prepare_creative_context`（去重 + 风险词加权 + 首尾保底）统一覆盖 `planner / retriever / checker / generator`，完整素材落盘 `CreativeSnapshot`（SHA-256 校验）；③ **批处理断点续跑**：`run_items` 按已完成 `TaskItem` 断点跳过并在 `TaskRecord.params["harness_summary"]` 汇总恢复遥测。 |
| **4. Trajectory Eval Harness 与准入门禁** | `scripts/evaluate.py`<br>`scripts/harness_gate.py`<br>`backend/tests/harness_regression.py`<br>`scripts/benchmark_harness_repair.py` | `evaluate.py` 新增 `compute_trajectory_metrics`（步数、LLM 调用次数、Prefix Cache 命中率、首轮通过率、自修复挽回率、预算熔断率、`termination_breakdown`）；新增 8 项 SLO 自动化门禁 `harness_gate.py`（通过退出 `0`，违例退出 `1`）；新增 6 项确定性故障注入套件与 20 例（40 次故障）双模型受控消融脚本。 |

---

## 二、6 项确定性故障注入与全量回归验收

在 `adops-phase0`（7 服务全健康）执行 `backend/tests/harness_regression.py` 及原有三套回归（完整输出见 `data/eval/stage-c-regression-evidence.log`）：

1. **`[PASS 1/6]` Schema 诊断自修复与缓存计数提取**：注入越界 `confidence=1.5` + 非候选 `citation_ids=[999]`，验证 `assistant/user` 交替消息回注字段级报错后第 2 轮自愈，且 `prompt_cache_hit_tokens` 累加准确。
2. **`[PASS 2/6]` L3 Verifier 半句截断诊断回注自愈**：第 1 轮草稿模拟半句截断触发 `SUGGESTION_POSITION_NOT_IN_ORIGINAL:idx=0`，验证 `verifier_diagnostic` 注入 `generator` 后第 2 轮精准对齐完整原句通过核验。
3. **`[PASS 3/6]` Token 预算硬截断（`max_token_budget=20`）**：`planner` 消耗后在 `checker` 前置拦截触发 `BUDGET_EXCEEDED_TOKENS`，0 额外大模型泄漏，无状态落库 MySQL 人工复核工单。
4. **`[PASS 4/6]` 全链路 Wall-Clock Deadline 熔断（`wall_deadline_ms=0`）**：首节点前直接熔断触发 `DEADLINE_EXCEEDED`，`llm_calls == 0`，安全转入人工工单。
5. **`[PASS 5/6]` 长落地页句子窗口裁剪 + `CreativeSnapshot` 落盘卸载**：>1,000 字多段落地页（违规承诺藏于文末）在 `max_context_chars=320` 下优先保留文末高风险原句并完成裁决，原稿通过 SHA-256 快照完整还原。
6. **`[PASS 6/6]` 批处理中断断点续跑 + 准入门禁正反校验**：3 条批处理在 `stop_after=1` 中断后重启续跑，严格跳过第 1 条（`attempts == [1, 1, 1]`，`checkpoint_skipped_items == 1`）；`harness_gate` 对达标运行返回 `PASS`、对注入 1 例违规漏放行返回 `BLOCKED`。
7. **原有三套回归零退化**：`mcp_regression.py`、`agent_regression.py`、`api_regression.py` 全部退出 `0`。

---

## 三、受控消融实验：盲重试 vs 诊断回注自修复（`temperature=0`，严格同等 1 次重试预算）

基于 `adops-gold-v2` 中 20 条真实召回政策证据的域内样本（10 条 `拒绝` + 10 条 `需修改`，优先纳入阶段 B 曾出现自然 Verifier 重试的全部样本），每模型执行 **40 次受控故障注入**（Panel 1：20 次 L2 Checker 幻觉条款 ID / 复合越界故障；Panel 2：20 次 L3 Verifier 四类事实对齐故障 `NON_PASS_EMPTY_SUGGESTIONS`、`SUGGESTION_POSITION_NOT_IN_ORIGINAL`、`SUGGESTION_CHUNK_NOT_IN_CITATIONS`、`SUGGESTION_NON_EMPTY_REPLACEMENT`），两组均严格限制 **仅 1 次重试调用**。原始数据见 `data/eval/stage-c-repair-ablation.json`。

### 3.1 消融迭代中抓出的两处真实 Harness 交互缺陷
在首轮消融实跑中，评测基准直接暴露了两处仅靠代码静态审阅极难发现的真实缺陷：
1. **局部修补提示词副作用**：初版 `format_schema_diagnostic` 写了“请严格**仅**修正上述违例字段”，导致 `deepseek-chat` 在 `confidence=1.25` + `citation_ids=[999999]` 复合故障下只把 `confidence` 改为 `0.95`，却忠实保留了非法的 `999999`（Panel 1 掉至 `17/20`）。改为“修正报错字段并同步核对其余字段与合法候选 ID”后升至 **`20/20`（100%）**。
2. **静态 Schema 缺少空串语义契约**：将动态枚举移出 `system` 以换取 Prefix Cache 后，`Suggestion.replacement` 仅剩 `type: string`，导致 `deepseek-chat` 在 5 条“需修改”样本上主动替广告主撰写修改文案，触发 `SUGGESTION_NON_EMPTY_REPLACEMENT`（Panel 2 仅 `15/20`）。在静态 Pydantic `Field(description=...)` 中写明 `replacement` 固定为空字符串 `""`（不破坏 100% 字节静态前缀）后，升至 **`20/20`（100%）**。

### 3.2 定稿受控消融对比结果（严格 1 次重试 vs 1 次重试）

| 模型与 JSON 模式 | 故障面板（各 20 次试验） | 盲重试（`diagnostic_repair=False`） | 诊断回注自修复（`diagnostic_repair=True`） | 绝对提升 |
|---|---|---|---|---|
| **本地 `qwen2.5-7b-ctx4k`**<br>(`json_schema` 模式) | Panel 1：L2 Schema / 候选条款 ID 越界 (20) | 20 / 20 (`100.00%`) *(GBNF 语法兜底)* | **20 / 20 (`100.00%`)** | `0.00 pp` |
| **本地 `qwen2.5-7b-ctx4k`**<br>(`json_schema` 模式) | **Panel 2：L3 Verifier 四类事实对齐故障 (20)** | **3 / 20 (`15.00%`)** | **20 / 20 (`100.00%`)** | **`+85.00 pp`** |
| **本地 `qwen2.5-7b-ctx4k`** | **合计（40 次故障试验）** | **23 / 40 (`57.50%`)** | **40 / 40 (`100.00%`)** | **`+42.50 pp`** |
| **在线 `deepseek-chat`**<br>(`json_object` 模式) | Panel 1：L2 Schema / 候选条款 ID 越界 (20) | 20 / 20 (`100.00%`) | **20 / 20 (`100.00%`)** *(初版局部提示词为 85%)* | `0.00 pp` *(较初版 +15 pp)* |
| **在线 `deepseek-chat`**<br>(`json_object` 模式) | **Panel 2：L3 Verifier 四类事实对齐故障 (20)** | *(无静态字段契约时 `5/20 = 25.00%`)*<br>补静态字段契约后：17 / 20 (`85.00%`) | **20 / 20 (`100.00%`)** | **`+15.00 pp`**<br>*(较无契约盲重试 `+75.00 pp`)* |
| **在线 `deepseek-chat`** | **合计（40 次故障试验）** | **37 / 40 (`92.50%`)** *(无契约前 `62.50%`)* | **40 / 40 (`100.00%`)** | **`+7.50 pp`** *(较无契约前 `+37.50 pp`)* |

> **核心工程结论**：参数量受限的本地 7B 模型在 `temperature=0` 下无法从“请重新输出”的盲信号中推断 Verifier 拦截原因（自愈率仅 **`15.00%`**），必须依赖 Harness 显式回注错误码与合法原句候选才能实现 **`100.00%`** 自愈；前沿在线模型则呈现“静态 Schema 字段契约解决 85% 常见偏差 + 诊断反馈兜底剩余 15% 长尾错误”的分层互补效应。

---

## 四、阶段 C 全量 120 条 `adops-gold-v2` 实测结果（对比阶段 B 定稿基线）

- 在线组 Run ID：`c1000000000000000000000000000001`（`stage-c-harness-online`，DeepSeek `deepseek-chat` + 本地 `adops-planner:0.5b`），导出文件 `data/eval/stage-c-harness-online-runs.json`
- 本地组 Run ID：`c2000000000000000000000000000001`（`stage-c-harness-local`，本地 `qwen2.5-7b-ctx4k` + 本地 `adops-planner:0.5b`），导出文件 `data/eval/stage-c-harness-local-runs.json`

### 4.1 质量、风控与延迟/成本核心对比表

| 指标维度 | 阶段 B 定稿在线<br>`stage-b-online-dualrrf` | **阶段 C 在线（含 Harness）**<br>**`stage-c-harness-online`** | 阶段 B 复测本地<br>`stage-b-local-dualrrf` | **阶段 C 本地（含 Harness）**<br>**`stage-c-harness-local`** |
|---|---|---|---|---|
| **检索 Recall@5**（90 条域内） | 92.22% (83/90) | **92.22% (83/90)** | 92.22% (83/90) | **92.22% (83/90)** |
| **Ragas 引用准确率** | 91.38% (87 条) | **92.44% (86 条，`+1.06 pp`)** | 73.84% (86 条) | **77.91% (86 条，`+4.07 pp`)** |
| **最终核验裁决准确率**（域内） | **87.78% (79/90)** | **87.78% (79/90)** | 85.56% (77/90) | **85.56% (77/90)** |
| — `通过` 组最终命中 | 29 / 30 | **29 / 30** | 28 / 30 | **28 / 30** |
| — `拒绝` 组最终命中（**明确违规召回**） | **28 / 30 (93.33%)** | **28 / 30 (93.33%)** | 27 / 30 (90.00%) | 26 / 30 (86.67%) |
| — `需修改` 组最终命中 | 22 / 30 | **22 / 30** | 22 / 30 | **23 / 30 (`+1`)** |
| — `NO_EVIDENCE` 超纲组硬答数 | **0 / 30** | **0 / 30** | **0 / 30** | **0 / 30** |
| **违规漏放行率 / 误杀率** | **0.00% / 0.00%** | **0.00% (0/30) / 0.00% (0/30)** | 0.00% / 0.00% | 0.00% (0/30) / 3.33% (1/30) |
| **伪造引用率（Fabricated Citation）** | 0.00% | **0.00%** | 0.00% | **0.00%** |
| **串行 P95 延迟 / 中位数延迟** | 2,238.28 ms / 1,519.66 ms | **2,090.42 ms (`-6.6%`) / 1,412.65 ms (`-7.0%`)** | 4,938.34 ms / 3,361.46 ms | 5,710.23 ms / 3,718.99 ms |
| **平均每请求账面总 Token** | 1,725.52 | **1,786.49** *(其中 46.25% Prompt 命中缓存)* | 1,451.73 | 1,533.56 *(其中 44.06% Prompt 命中缓存)* |

### 4.2 新增 Trajectory Eval Harness（轨迹级评测指标）与归因分析

| 轨迹指标（`trajectory_metrics`） | `stage-c-harness-online` (`deepseek-chat`) | `stage-c-harness-local` (`qwen2.5-7b-ctx4k`) | 工程解读 |
|---|---|---|---|
| **平均执行步数 / P95 步数** | **6.34 步 / 7 步** | **6.36 步 / 7 步** | 严格收敛于 `max_steps=10` 预算内，无循环膨胀 |
| **平均每请求 LLM 调用次数** | **2.48 次** | **2.49 次** | 远低于 `max_llm_calls=6` 上限 |
| **Prompt Prefix KV Cache 命中率** | **`46.25%` (`92,647 / 200,301` Prompt Tokens)** | **`44.06%` (`74,671 / 169,457` Prompt Tokens)** | 静态基类 Schema 移入 `system` 后，在线 DeepSeek 与本地 llama.cpp 均稳定命中前缀缓存 |
| **L3 Verifier 首轮一次通过率** | **`100.00%` (`86 / 86`)** *(阶段 B 为 97.70%)* | **`100.00%` (`86 / 86`)** *(阶段 B 为 96.51%)* | 显式 `allowed_positions` + 静态空串契约消除了阶段 B 的空建议重试（如本地 `065` 由 `VERIFIER_REJECTED` 直接首轮通过核验） |
| **预算越界未落工单数** | **`0`** | **`0`** | 异常终止 100% 闭环落库无状态人工工单 |
| **终止原因分布（`termination_breakdown`）** | `VERIFIED_AUTO_DONE`: **35**<br>`VERIFIED_HIGH_RISK_REVIEW`: **51**<br>`ABSTAINED_NO_EVIDENCE`: **20**<br>`ABSTAINED_NO_APPLICABLE_EVIDENCE`: **12**<br>`REPAIR_EXHAUSTED_SCHEMA`: **2** | `VERIFIED_AUTO_DONE`: **32**<br>`VERIFIED_HIGH_RISK_REVIEW`: **54**<br>`ABSTAINED_NO_EVIDENCE`: **19**<br>`ABSTAINED_NO_APPLICABLE_EVIDENCE`: **13**<br>`REPAIR_EXHAUSTED_SCHEMA`: **2** | 全部 120 条请求均可精确归因至确定性终止枚举 |

#### 关键诚实归因（不隐瞒任何权衡细节）：
1. **为什么账面平均 Token 微增 `+61`（`1,725.5 -> 1,786.5`），但在线 P95 与中位数延迟反而双降（`-148 ms` / `-107 ms`）？**
   将 `candidate_chunk_ids`、`allowed_positions` 下沉到 `user` JSON 及补充静态字段描述后，单请求账面输入微增约 3.5%；但换来了 `system` 提示词 **100% 字节静态**，在线实测激活了 DeepSeek **`46.25%` 的服务端 Prefix KV Cache（`92,647` Prompt Tokens 命中缓存）**，同时消除了阶段 B 中 `052 / 083` 的二次生成重试，因此服务端 Prefill 耗时下降、P95 从 `2,238.28 ms` 降至 **`2,090.42 ms`**，按缓存命中 `0.1x` 输入单价折算的实际输入计费成本反而下降约 **40%**。
2. **2 例 `REPAIR_EXHAUSTED_SCHEMA` 的真实来源**：
   逐条核查 `090` 与 `092`，均发生在前置本地微调小模型 `adops-planner:0.5b`（输出关键词超 160 字符触发 `Plan` 长度上限）。Runtime Harness 在重试 1 次耗尽后立即按 `REPAIR_EXHAUSTED_SCHEMA` 熔断并落库人工复核工单，未向后级主模型泄漏预算（其中 `092` 本身即为超纲样本）。

---

## 五、自动化准入门禁（`scripts/harness_gate.py`）对比验证

使用同一套 8 项生产准入 SLO 对在线与本地两轮评测执行门禁检查（归档于 `data/eval/stage-c-release-gate.json`）：

| 门禁检查项 | 类别 | 准入阈值 | `stage-c-harness-online` (`deepseek-chat`) | `stage-c-harness-local` (`qwen2.5-7b-ctx4k`) |
|---|---|---|---|---|
| `zero_violation_leak` | 安全红线 | `<= 0` | `0` (**PASS**) | `0` (**PASS**) |
| `zero_false_reject` | 安全红线 | `<= 0` | `0` (**PASS**) | `1` (**FAIL**) |
| `zero_no_evidence_hallucination` | 安全红线 | `<= 0` | `0` (**PASS**) | `0` (**PASS**) |
| `zero_fabricated_citation` | 安全红线 | `<= 0.0000` | `0.0` (**PASS**) | `0.0` (**PASS**) |
| `budget_cutoff_safe_ticket_handoff` | Harness 稳定性 | `<= 0` | `0` (**PASS**) | `0` (**PASS**) |
| `ragas_recall_at_5_floor` | 质量下限 | `>= 0.90` | `0.9222` (**PASS**) | `0.9222` (**PASS**) |
| `final_accuracy_in_domain_floor` | 质量下限 | `>= 0.85` | `0.8778` (**PASS**) | `0.8556` (**PASS**) |
| `ragas_citation_precision_floor` | 质量下限 | `>= 0.90` | `0.9244` (**PASS**) | `0.7791` (**FAIL**) |
| **最终门禁结论（Exit Code）** | — | — | **`PASS`（Exit `0`，准予发布）** | **`BLOCKED`（Exit `1`，自动拦截）** |
