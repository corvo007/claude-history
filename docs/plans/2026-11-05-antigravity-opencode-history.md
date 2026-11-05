# Antigravity / OpenCode 历史导入实施记录

日期：2026-11-05。状态：本机实现、真实数据导入与检索验证完成。

## 目标和来源

将 Antigravity 与 OpenCode 的原生对话记录接入现有清洗、FTS 和字段分块向量
索引。默认跨四个 agent 检索；`source` 支持单独筛选，保持既有 MCP 工具名。

| 来源 | 正文 | 可选元数据 | 实际核验版本 |
|---|---|---|---|
| Antigravity | `.gemini/antigravity/conversations/*.db` 中的 `steps.step_payload` | `trajectory_metadata_blob`、`conversation_summaries.db` | 2.28.2 |
| OpenCode | `.local/share/opencode/opencode.db` 的 `session_v2/session_message/session_part` | 会话标题、项目、模型、父会话 | 2.2.5 |

OpenCode 也支持 v1 的 `session/message/part` SQLite 结构，有独立合成数据库测试。
Antigravity 的 protobuf 字段编号以本机应用 language_server 内嵌的
`gemini_coder.Step`、`CortexStepUserInput`、`CortexStepPlannerResponse`、
`ChatToolCall` 等 descriptor 为依据。运行时使用标准库 wire reader 解析已知字段，
不依赖运行中的应用、私有接口或从二进制里抽取的文本。

## 清洗和同步语义

- 保留完整用户文本、助手正文、可见思考、子代理提示和结果；保留没有回复的真实问题。
- OpenCode v2 优先使用 `metadata.displayText`，剥离 UI 自动追加的引用外壳。
  完整粘贴文档仍保留。v1 排除 synthetic/ignored 用户文本和 compaction summary。
- Antigravity 在原始与 modified response 中选取一个正文，避免重复。普通工具执行
  step 依据 call ID 与 planner 中的调用合并；工具失败状态保留。
- 去除系统/上下文注入、签名、压缩重放、进度和普通工具输出。后台命令的
  task_notification 不当成用户或助手对话。未知 protobuf 字段不作文本回退。
- 工具沿用共享 normalizer，原始名称保留；新增原生工具别名和核心参数映射，
  普通摘要仍限制为 1,000 字符。子代理内容没有该截断。
- 新来源会话 ID 带 `antigravity:` / `opencode:` 前缀，避免与旧来源 UUID 冲突。
- 原始 SQLite 只通过临时快照读取，包含提交到 WAL 的数据，不修改原库。
  复制前后检查主文件与 WAL 的 inode/mtime/size；持续变化时明确失败，等待重试。
- `source_sync_state` 按原始路径、会话 ID 和清洗后的内容指纹记录增量状态。
  带 project/session 筛选的导入不会错误缓存整个数据库。
- 新内容沿用既有向量失效标记与索引管线。默认 MCP 启动增量导入现在包含四种来源。

## 检索和界面

CLI、MCP 的 `search/list_sessions`、Web API 和 WebUI 支持两个新增来源。
Antigravity 支持 `agy` 别名，Claude 保持 `cc/claude_code` 别名。WebUI 显示来源标签。
FTS 和向量候选先按来源/项目过滤再限制数量，避免大来源挤掉小来源的匹配结果。

## 验证结果

本机真实导入零错误，二次增量导入全部判为未变，未重复生成轮次：

| 来源 | 会话数 | 对话轮次 | 清洗后工具调用 |
|---|---:|---:|---:|
| Antigravity | 3 | 8 | 194 |
| OpenCode | 13 | 49 | 613 |

保留既有 Claude Code 1,267 个会话 / 18,650 轮与 Codex 711 个会话 / 7,980 轮。
完整索引达到 234,045 个向量，`dense_index_complete=1`。

- `python -m unittest discover -s tests -q`：53 项通过，覆盖既有来源回归、新来源
  的长文本/清洗、WAL、流式 part、增量与筛选、FTS/向量候选过滤、Web API。
- `npm ci --ignore-scripts --include=optional` 后，以锁文件依赖执行 `npm run build`。
- 使用 FastMCP Client 调用真实数据库：两个新增来源的 FTS、dense、hybrid 搜索，
  以及列表和读取均通过。语义查询实际使用 BGE-M3 MPS。
- 修改历史库前保存了 SQLite 一致备份，原始两种 agent 数据库保持原样。

## 范围和后续兼容

本次不支持早期 Antigravity `.pb` 文件或 pre-SQLite OpenCode JSON 目录。
遇到未知数据库/step 格式明确报错并保留之前的导入状态。已有 MCP 进程需要重连
以载入新代码、来源说明和 source 筛选；后续新建连接自动加载。

依据：[OpenCode 官方存储说明](https://dev.opencode.ai/v2/docs/troubleshooting/)、
[sqlite-vec KNN](https://alexgarcia.xyz/sqlite-vec/features/knn.html)，以及本机原始
SQLite schema、Antigravity 2.28.2 内嵌 protobuf descriptor 与上述测试。
