# AdOps MCP Tool 契约

通过独立服务的 `/mcp` 使用 Streamable HTTP。`tools/list` 返回 `inputSchema` 与 `outputSchema`。传参使用 `{"request": {...}}`，内部对象由 Pydantic 校验。每份业务输出均带 `trace_id` 与 `policy_version`。证据包括条款编号、原文、来源、生效期和政策版本。

| Tool | 用途与触发条件 | 输入 | 输出 | 数据权限 |
| --- | --- | --- | --- | --- |
| `search_ad_policy` | 问答或预审前检索原文 | `keyword`，可选 `category` | `evidence` 与 `degraded`。无命中时证据为空 | 只读政策、切块、BM25 和向量索引，五种角色可用 |
| `check_creative_compliance` | 取得有效证据后对文本或图片描述预审 | `creative_text` 或 `image_description`，`evidence` 中每项含 `chunk_id` 与 `policy_version` | `verdict`、`risk_level`、`confidence`、引用原文 | 只读政策与切块，五种角色可用 |
| `submit_workflow` | 为高风险、低置信度、申诉或巡检预警创建工单 | `session_id`、`type`、`idempotency_key`。裁决和证据由会话提供 | `ticket_id` 与 `status` | 在 JWT 的 `advertiser_id` 范围内读取会话、写入工单。广告主仅可发起申诉，法务角色无写权限 |
| `build_appeal_pack` | 从申诉工单查找历史证据 | `ticket_id` | 素材快照、版本化引用、裁决链路摘要与 `missing` 项 | 在 JWT 的 `advertiser_id` 范围内读工单、会话、快照、政策、审计。广告主面向自身的摘要隐去存储地址 |

JWT 在服务入口校验，角色和广告主权限在工具层复核。超时由 `MCP_TIMEOUT_SECONDS` 设置。超时或数据库暂时错误只同步重试一次。工单重试沿用同一 `idempotency_key`，再次遇到暂时错误则进入持久化 Redis 队列。调用限额由 `MCP_RATE_PER_MINUTE` 设置。

参数错误对应 `INVALID_ARGUMENT` 或 MCP 的输入 Schema 校验错误。认证或越权对应 `FORBIDDEN`。裁决证据为空或不足对应 `NO_EVIDENCE`。超时、暂时不可用与限流对应 `SYSTEM_BUSY`。模型基于工具结果生成解释，人工保留最终决定权。
