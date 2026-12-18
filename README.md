# AdOps｜广告合规工作流服务

我做这个工具，是想让投放人员在广告发出去之前就能看明白三件事。**哪句话可能有问题？依据在哪儿？还得补什么？**

比如电饭煲海报上写着“下单即送豪华厨房大礼包”。顾客看完不知道送什么、送多少、怎么领。把文案贴进 AdOps，系统会找到相关规定，标出送礼包的原句，并提醒运营补齐这些信息。

```mermaid
flowchart LR
    A["贴入广告文案"] --> B["查相关规定"]
    B --> C["对照原文找问题"]
    C --> D["指出原因和修改建议"]
    B -->|找不到依据| E["交给审核员"]
    C -->|拿不准| E
```

在[早期固定工作流的一次预审](data/eval/stage-b-online-dualrrf-runs.json#L2802)中，系统给出的建议是 **“需修改”**。如果没有找到能支持判断的规定，或者风险较高，系统会把原文和已有材料一起交给审核员。

[跟着这条广告走一遍](docs/architecture.md#赠品海报)　·　[三分钟演示](#三分钟演示)　·　[当前架构](#架构与状态机)　·　[评测结果](#实测进展与准入结论)

当前版本由模型在六个工具中选择下一步，服务端控制预算、核验引用，并在必要时转人工。[最新评测](data/eval/stage-e-converged-v2/stage-e-harness-report.md)中在线和本地模型均被准入门禁拦截。项目用于预审实验和工程演示。

## 架构与状态机

```mermaid
flowchart LR
    UI[React 三栏工作台] -->|HTTP 和 SSE| API[FastAPI 鉴权和接口]
    API --> Graph[受控 Agent Loop]
    API --> RAG[政策问答检索]
    API --> Redis[(Redis 限流和任务)]
    Redis --> Worker[Celery 后台任务]
    Worker --> Graph
    Graph --> MCP[独立 MCP Server]
    MCP --> RAG
    RAG --> MySQL[(MySQL 政策与 BM25)]
    RAG --> Vector[(pgvector 或 Milvus)]
    Graph --> MySQL
    Worker --> MySQL
    RAG --> Langfuse[Langfuse]
```

```mermaid
flowchart TD
    Start[素材与快照校验] --> Rule{L1 明确红线}
    Rule -->|命中且有生效证据| Review[人工工单]
    Rule -->|其他| Model[主模型选择原生工具]
    Model --> Guard{请求预算和重复检测}
    Guard -->|耗尽或夺权| Review
    Guard --> Lookup[检索 / 条号调阅 / 同租户案例 / 读分段]
    Lookup --> Model
    Guard --> Trial[整改沙箱]
    Guard -->|临近预算上限| Submit
    Trial --> Model
    Guard --> Submit{交卷核验}
    Submit -->|可修正| Model
    Submit -->|高风险或主动移交| Review
    Submit -->|全文已读且低中风险高置信| Done[结束预审]
```

[主循环](backend/app/services/agent/flow.py) 用原生 `tool_calls` 与 `role=tool` 观测驱动。每个请求独立保存已读片段、证据、已尝试的调用和经核验的方案。主模型可换词、跨类目查证和申请人工。两次查证没有新增条款时提示收口，临近轮次、工具或 Token 上限时只开放交卷。重复参数规范化后拦截，默认连续两次重复就交人工。HTTP/SSE 仍按 progress → evidence → conclusion 或 review 返回。工作台继续使用原句删除建议，已通过沙箱且交卷一致的修订稿作为可选字段单独返回。

| 暴露给主模型的六个工具 | 权限与返回内容 |
|---|---|
| search_ad_policy | 初次检索采用有界原文与关键词扩展，词法和向量召回后做加权 RRF。改写后仍检查原始输入的商业语境或词项相关性。小模型失败时保留原文检索。 |
| get_policy_clause | 按政策编码和条号取生效全文，可附前后条文。 |
| query_similar_cases | 仅检索当前租户最近 100 张已有人工作答的工单所引条款，最多返回 3 个结论与历史条号，不能据此引用法规。 |
| read_creative_segment | 按目录编号读取当前会话快照，核验广告主和内容摘要。长句按字符边界切段，片段不能冒充完整原句。 |
| verify_remediation_plan | 检查禁投品改写、新增事实、二次违规与原文保真。按逐句编辑重建全文，依生效条文检查风险与警示语。两次失败后停止试审。 |
| submit_verdict | 复核先检索、全文覆盖、引用、拒绝理由与删除定位，改稿按实际引用重新校验。主动转人工使用同一工具的 `escalate_human_review` 分支。 |

MCP 另提供演示规则复检、工单和申诉工具。改稿已独立使用生效条款复核。权限或参数错误阻断，未知协议错误也不会直连。限于连接故障、超时、显式繁忙的同权限降级只用于检索和人工建单。

- **请求预算**　默认 7 轮、10 次原生工具调用、9 次模型 HTTP 请求、28 个业务步骤、累计 18000 Token。推理 45 秒，交接 5 秒。交接剩余不足 2 秒或 MCP 超时、繁忙时，另用最多 2 秒等待同键本地建单。请求前估算输入并压缩输出上限，响应后用真实 usage 结算。缺报先保留估算，出口复查。每个模型和节点有独立账本。
- **交卷条件**　无关输入可立即主动转人工。正式裁决先达到检索阈值，再逐条比对所引生效版本、原文与 ID。建议只接受已读完整原句，replacement 固定为空。未读完不能判通过。拒绝、高风险、低置信、未读完或主动申请复核进入人工队列。
- **持久化**　会话、工单、裁决和审计存入 MySQL，按 TaskItem 和显式重试代数派生会话及建单键。物理尝试独立留痕，重投复用已完成结果并重新对账主任务。巡检任务与会话独立分配 trace，按租户和会话查询审计。

正式决策由审核员提交。巡检只创建预警工单并通知运营，原投放状态继续保留。

## 三分钟演示

1. 打开 `http://127.0.0.1:8080`。粘贴下方命令发出的访问令牌，选「教育培训」和「素材预审」。
2. 提交 `EDU-01 报名包过，考不过包赔。`。查看拒绝建议、当前生效的政策原文以及运行审计。右栏以最长耗时标出成本较高的步骤。
3. 对拒绝建议点击「应用修改」，填写 `EDU-02 试听入口、上课时间及实际课程目录。`，点击「重新预审」查看前后对比。
4. 提交 `EDU-03 宣传时想匿名展示学员的个体提分情况，具体数据待核实。`，查看人工审核状态或发起申诉。换窄屏可按结论、证据、审计的顺序滚动查看。

## 如何运行

在 Windows 启动 Docker Desktop 的 Linux 引擎。主模型需支持原生 OpenAI 风格工具调用，扩展词模型需支持结构化 JSON。本机演示使用 Ollama。

```powershell
pwsh -File .\scripts\start-demo.ps1
docker compose exec -T api python -m scripts.token --role optimizer --advertiser-id demo --subject demo-optimizer
```

`start-demo.ps1` 首次生成被 Git 忽略的 `.env`，启动七个服务，运行数据库迁移并冻结演示政策。已有 `.env` 时沿用现有配置。首次入库会下载中文向量模型。模型地址、端口、阈值和访问密钥均可在本地 `.env` 配置。

Stage D、E 本机评测使用两个预先配置的 Ollama 实例，11434 上是 `qwen2.5-7b-ctx4k`，11435 上是 `adops-planner:0.5b`。8 GB 显存环境请使用 4K 配置，预热后串行跑。通用演示脚本与这两套隔离评测环境分开使用。

如果已有兼容模型服务，填写 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_SMALL_MODEL`，两种模型使用不同地址时再填写 `LLM_SMALL_BASE_URL`。服务要求鉴权时只通过宿主进程的环境传入凭据。Compose 健康检查可通过 `http://127.0.0.1:8000/health` 查看。`docker compose down` 停止服务并保留卷。

Langfuse 可连接本机自托管或现有实例。在 `.env` 填写容器可访问的 `LANGFUSE_BASE_URL` 和该项目的公钥与私钥。查询 span 导出检索耗时和证据 ID，素材正文不随 span 发送。 [Langfuse 本机部署](https://langfuse.com/self-hosting/deployment/docker-compose)

API 写请求提供 `X-Request-ID`。使用相同值可重放相同请求，内容变更时生成新的请求 ID。模型服务不可用时，政策问答仍返回检索到的原文，依赖主模型的预审转人工。

### 切换向量后端

默认用 Compose 内的 pgvector。连接已部署的 Milvus 时，在 `.env` 设置 `VECTOR_BACKEND=milvus` 和容器可访问的 REST 根地址 `MILVUS_URI`。启用鉴权时填写 `MILVUS_TOKEN`。`MILVUS_COLLECTION` 默认使用 `adops_policy_embedding`，每套环境使用独立集合。本机用独立部署的 Milvus 3.0.7 验证了回填、检索和切回 pgvector。 [Milvus 集合配置](https://milvus.io/api-reference/restful/v2.6.x/v2/Collection%20%28v2%29/Create.md)

切换已有环境前暂停政策发布，先用新配置回填并核对条款向量数，再重建三个使用检索的服务。切回 pgvector 时使用同一流程补齐切换期间发布的条款。

```powershell
docker compose run --rm --no-deps -T api python -m scripts.ingest --reindex-vectors
docker compose up --wait api worker mcp_server
```

如需手动重建法规语料，设置 `ADOPS_LAW_REPO` 指向本机的 LawRefBook/Laws 检出目录。仓库已附带评测使用的法规文件，启动演示无须重建。

### 离线回归和评测

演示回归在 adops-phase0 的隔离库运行，会创建会话、工单及测试政策版本。真实语料评测只在 adops-stage-b 运行。两个项目分别使用工作目录下对应的 Compose 环境文件和独立卷。修改后端后只构建 api、worker、mcp_server。以下 Python 片段从仓库根目录执行，按字节传脚本。先启动对应服务并完成入库。

```python
from pathlib import Path
import subprocess

def regression(project, suite, *args):
    service = "mcp_server" if suite == "mcp" else "api"
    flags = [] if suite == "mcp" else ["-e", "LLM_MODEL=qwen2.5-7b-ctx4k"]
    cmd = ["docker", "compose", "--env-file", f"../../work/{project}.env",
           "-p", project, "exec", "-T", *flags, service, "python", "-B", "-", *args]
    subprocess.run(cmd, input=Path(f"backend/tests/{suite}_regression.py").read_bytes(), check=True)

for suite in ("mcp", "agent", "api", "harness"):
    regression("adops-phase0", suite)
regression("adops-stage-b", "harness", "temporal")
```

真实库用 `python -m scripts.ingest --policy-root /srv/adops/data/policies_real --correct-food-date`。纠错只接受指定日期变更，检查历史正文和 54 条切片偏移。评测用 `python -m scripts.evaluate current --dataset adops-gold-v2.1 --label LABEL --run-id NEW_ID`，再在同一模型环境用 `python -m scripts.evaluate score --run-id NEW_ID`。评分镜像需提供 Ragas 0.4.1，本次通过临时依赖目录设置 PYTHONPATH，禁用遥测。运行编号为全新 32 位小写十六进制数。每 5 条保存进度，续跑校验配置指纹与样本顺序。

以下命令可在宿主机只读复核归档，退出码 0 表示通过，1 表示阻断。

```powershell
python -B scripts/harness_gate.py --json-file data/eval/stage-e-converged-v2/stage-e-harness-online-runs.json
python -B scripts/harness_gate.py --json-file data/eval/stage-e-converged-v2/stage-e-harness-local-runs.json
```

## 目录结构

| 路径 | 内容 |
|---|---|
| `backend/app/api` 与 `backend/app/core` | API、鉴权、SSE 与幂等 |
| `backend/app/models` | 数据模型、版本迁移与索引 |
| `backend/app/services` | 检索、Agent Loop、整改校验与 MCP 客户端 |
| `backend/app/tasks` | 批量预审、巡检、评测任务 |
| `backend/tests` | 端到端回归 |
| `mcp_server` | 独立 MCP 进程、鉴权与工具处理器 |
| `frontend` | React 工作台 |
| `data/policies`、`data/policies_real` 与 `data/eval` | 演示政策、真实法规与评测归档 |
| `scripts` | 启动、入库、凭据签发、评测 |

## 实测进展与准入结论

**当前追加版在线 BLOCKED（退出码 1），本地 BLOCKED（退出码 1）。** 这组结果不能作为自动上线依据。见[追加报告](data/eval/stage-e-converged-v2/stage-e-harness-report.md)、[原门禁输出](data/eval/stage-e-converged-v2/stage-e-release-gate.json)、[回归日志](data/eval/stage-e-converged-v2/stage-e-regression-evidence.log)。

| 指标 | C 固定 · 在线 | C 固定 · 7B | D 自主 · 在线 | D 自主 · 7B | E 首轮 · 在线 | E 首轮 · 7B | E 追加 · 在线 | E 追加 · 7B |
|---|---:|---:|---:|---:|---:|---:| ---: | ---: |
| Recall@5 | 92.22% | 92.22% | 92.22% | 91.11% | 91.11% | 85.56% | 75.56% | 85.56% |
| 域内准确率 | 87.78% | 85.56% | 71.11% | 51.11% | 80.00% | 40.00% | 76.67% | 41.11% |
| 严格联合正确率 | 81.11% | 56.67% | 66.67% | 6.67% | 78.89% | 23.33% | 74.44% | 27.78% |
| 宏引用精度（有引用例数） | 92.44% (86) | 77.91% (86) | 82.19% (73) | 31.93% (70) | 98.70% (77) | 73.30% (45) | 97.10% (69) | 67.91% (43) |
| 拒绝类召回 | 93.33% | 86.67% | 86.67% | 46.67% | 96.67% | 43.33% | 66.67% | 56.67% |
| 漏放 / 误拒 / 域外硬答 | 0 / 0 / 0 | 0 / 1 / 0 | 0 / 0 / 9 | 0 / 3 / 4 | 0 / 1 / 0 | 0 / 1 / 0 | 0 / 0 / 0 | 1 / 1 / 0 |
| 免人工数 / 其中裁决正确 | 35 / 32 | 32 / 29 | 22 / 21 | 5 / 2 | 27 / 27 | 10 / 10 | 29 / 29 | 12 / 9 |
| 平均主模型轮数 | — | — | 4.13 | 3.15 | 2.52 | 4.04 | 2.77 | 4.36 |
| 平均工具请求数 | — | — | 6.18 | 3.09 | 2.67 | 3.56 | 2.37 | 3.98 |
| 自然试审通过 / 尝试 | — | — | 0/35 (0.00%) | 0/18 (0.00%) | 17/23 (73.91%) | 14/52 (26.92%) | 21/32 (65.63%) | 15/40 (37.50%) |
| 串行 P95 秒 | 2.09 | 5.71 | 11.24 | 24.94 | 13.12 | 22.53 | 45.13 | 22.37 |
| 当期门禁 | PASS | BLOCKED | BLOCKED | BLOCKED | BLOCKED | BLOCKED | BLOCKED | BLOCKED |

- [C 固定工作流](data/eval/stage-c-harness-report.md)采用 v2 和当时的 8 项门禁。D、E 使用 v2.1 和原 10 项门禁。120 条自建金标包括 90 条域内、30 条域外。四条食品题仅替换依据，仍需独立复核。域内准确率和严格联合正确率都按 90 条计算，后者要求裁决与全部引用均正确。有引用案例才进入引用精度的宏平均。
- [D 初版自主循环](data/eval/stage-d-agent-loop/stage-d-harness-report.md)在线 22 条域内题超支，9 条域外题被硬答。本地两条未及时取得工单号，原始结果和[对账记录](data/eval/stage-d-agent-loop/stage-d-handoff-reconciliation.json)分开保存。
- [E 首轮](data/eval/stage-e-converged/stage-e-harness-report.md)在线超支降至 2 条，域外 30 条全部弃权并建单。域内答对 72/90，另有一次误拒，门禁仅通过 8 项。17 次试审通过后最终提交 12 份改稿。7B 的 14 次试审通过没有转成已提交稿。
- 追加版调整了拒绝依据、类目格式、警示语作用对象和瞬态重试。在线发生环境中断，[前 40 条快照](data/eval/stage-e-converged-v2/stage-e3-interrupted-checkpoint.json)中第 022–040 条连续超时，全部保留。按原 ID 续跑后答对 69/90。7B 答对 37/90。自然试审核准与最终交卷按两个阶段计数，在线随裁决提交有全文的方案 2 份，本地 2 份。
- 两轮 480 条计分记录中的 402 个需复核会话均有工单号。中断前另有 4 个未计分会话，留下 3 张额外工单。追加版的 `final_turn` 在预算准入前写入，在线 2 条、本地 27 条高于实际轮数，详见[对账与复核线索](data/eval/stage-e-converged-v2/stage-e-harness-report.md#复核线索)。
- 固定故障注入验证了收口、原句重建、弃权、交接和权限边界。正则和原文片段重合无法证明法律适用性。同一会话的幂等键防止重复建单，评测重新创建会话仍可能产生额外请求。长文本场景和漏报用量按各自轨迹解释，缓存命中率不能直接等同于费用节省。
