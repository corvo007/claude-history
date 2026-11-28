# Claude Code + Codex 历史统一搜索实施记录

日期：2026-07-24

## 目标

在现有 `claude-history` MCP 上增加 Codex 历史适配器。两个客户端共用一个
`history.db`、一个 FTS/向量索引和同一组 MCP 工具；默认统一检索，同时允许
通过 `source=claude|codex` 区分和过滤来源。

## 数据源决策

- Claude Code：`~/.claude/projects/**/*.jsonl`
- Codex 正文：`~/.codex/sessions/**/rollout-*.jsonl`
- Codex 元数据：最新的 `~/.codex/state_*.sqlite`，仅用于补充标题、项目、
  模型和线程来源
- `history.jsonl` 只有用户输入，不足以恢复完整对话
- `logs_*.sqlite` 属于诊断传输日志，不作为稳定正文来源

原始 rollout 是正文 source of truth。状态库不可用时仍可导入，只会缺少部分
侧边栏元数据。

## Codex 解析语义

1. `event_msg.user_message` 和 `event_msg.agent_message` 是用户/助手正文的
   canonical channel。
2. Response API 中 `role=user` 的 AGENTS、权限、环境与协作模式注入不构成
   用户轮次。
3. `session_meta.id` 是当前 rollout 的唯一线程 ID。子代理中同时出现的
   `session_meta.session_id` 是共享的根任务分组 ID，不能作为数据库主键。
4. `thread_rolled_back` 会删除已经回滚的尾部轮次。
5. function/custom/web/tool-search/image 调用统一映射到 `tool_calls`；只有
   agent 类工具保留完整 prompt/result，其余只存摘要，沿用 Claude 清洗策略。
6. 没有真实用户事件、只有运行时指令的子代理 rollout 不生成伪用户轮次。

## 统一数据库与查询

`sessions` 新增：

```text
source, source_path, forked_from_id, originator, title,
thread_source, model, reasoning_effort
```

旧库迁移时所有既有 session 回填为 `source=claude`。`clean.py` 默认发现两种
来源，也可用 `--source-type claude|codex` 限定。`search` 与
`list_sessions` 增加可选 `source` 参数；留空时跨来源检索。所有搜索结果和
`read` 输出显式显示来源。

## 真实数据验证

2026-07-24 对本机 387 个 Codex rollout（约 2 GB）做了隔离数据库全量验证：

- 378 个有真实用户轮次的唯一 session
- 5,365 个 turns
- 202,521 个 tool calls（验证期间活跃文件继续增长，最终值会略变）
- 0 个解析错误
- 0 个以 AGENTS/environment/permissions 注入开头的用户轮次

目标线程 `019f8d87-8f02-7132-a04e-98852247af13` 成功恢复为：

- 来源：`codex`
- 标题：`迁移历史对话搜索 MCP (2)`
- 父线程：`019f8d57-8b51-7880-bafa-4f014ec2d417`
- 最后一轮用户请求完整保留，助手文本为空，符合当时请求失败未得到响应的事实

在现有 1,169 个 Claude session 的在线备份副本上完成迁移演练，迁移后
1,547 个 session（Claude 1,169 + Codex 378），既有向量不丢失。FastMCP
协议实测确认默认统一搜索、`source=codex` 命中、`source=claude` 排除、
`read` 显示来源。

## 兼容性

MCP server 名和环境变量 `CLAUDE_HISTORY_DB` 暂时保留，避免破坏已有 Codex
和 Claude Code 配置。项目内部已变成多来源实现，未来如改名应单独做完整配置
迁移，而不是在本次适配中同时改变发现入口。

## 第二阶段：统一清洗语义

Claude 与 Codex 不再各自维护工具摘要分支。`tool_normalization.py` 统一输出：

```text
tool_name   原始工具名，保留来源差异与可追溯性
tool_kind   跨来源规范操作类型
summary     最长 1,000 字符的核心参数摘要
is_error    由工具结果状态提取
```

主要映射包括：

| `tool_kind` | Claude | Codex |
|---|---|---|
| `command` | `Bash` | `exec_command`, `shell_command`, `shell` |
| `file_change` | `Edit`, `Write` | `apply_patch` |
| `file_read` | `Read` | 原生读工具（若存在） |
| `code_search` | `Grep`, `Glob` | 对应原生搜索工具 |
| `web_search` / `web_fetch` | `WebSearch`, `WebFetch` | `web_search_call`, `web.run` 复合 action |
| `plan` | `TodoWrite`, `TaskCreate/Update` | `update_plan` |
| `agent_*` | `Agent`, `Task`, `TaskOutput`, `SendMessage` | `spawn_agent`, `wait_agent`, `followup_task` 等 |
| `mcp` | `mcp__*` | 独立 `namespace` + 原始工具名 |

未知工具只保留 `tool_name`，不序列化参数 JSON。空 `write_stdin/send_input`
轮询不入库。普通工具结果只更新 `is_error`；Agent prompt/result 完整保留。
真实但未得到助手回复的用户轮次不再删除。Codex Response Annotations 只保留
`My request for Codex` 后的真实请求，剥离 UI 外壳。

Codex 的 deferred App/plugin/MCP 调用不会把 namespace 拼进工具名，而是保存为
独立字段（例如 `name=list_threads, namespace=codex_app`）。适配器保留原始
`tool_name=list_threads`，同时据 namespace 归类为 `mcp` 并提取 query/path
等核心参数。`web.run` 的 `search_query/open/click/find` 等嵌套数组也按实际
结构提取，不把完整参数 JSON 塞进摘要。

旧库里 1,145 个已没有原始 JSONL、只剩数据库副本的 Claude session 不删除。
迁移按其原始工具名回填 `tool_kind`，已有正文、摘要和 Agent 结果保持原样。

## 第二阶段：完整字段索引

原实现的一个 turn 一个 512-token 向量会静默截断长 thinking。实测：

- thinking 最大 350,805 字符
- 单 turn 全部可搜索字段最大约 601,609 字符
- Agent result 最大约 37,951 字符

新索引分为两条独立但覆盖一致的通道：

1. `turns_fts`：每个 turn 一行，完整索引 `user_text`、`assistant_text`、
   `thinking`、`agent_prompt`、`agent_result`、`tool_summary`。
2. `search_documents` + `vec_documents`：上述字段按字段分块嵌入。普通工具
   摘要先在 turn 内聚合再分块，Agent prompt/result 保持独立内容。

GPU 模式先做长上下文预分块，再用 BGE-M3 自己的 tokenizer 精确细分。前缀
token 数也计入预算，因此写入向量前可以硬保证不超过模型 512-token 上限。
查询先找 chunk，再把同一 turn 的多个 chunk 折叠为最佳距离；不会因 thinking
更长、chunk 更多而重复加分。FTS 与 dense 最后仍在 turn 层做 RRF。

隔离库最终验证：

- 22,649 turns 完整进入 FTS
- 104,110 个预分块
- BGE 精确分块后 192,280 个 dense documents
- 对 192,280 个最终文本逐个重新 tokenize：最大 510 tokens，超过 512 的为 0
- 104,110 块假向量全量写入、重复更新返回 0，增量幂等
- FTS 可从 thinking、Agent prompt/result、工具名/kind/摘要单独召回
- dense 搜索对同一 turn 的多块只返回一个 turn

FTS 查询先尝试完整短语，短语零命中时再退回分词 OR 召回。这样长查询不会
因为关键词不连续而假报“无结果”，同时仍优先把精确短语排在前面。

## 并发与可用性

索引锁的根因是旧实现会仅凭锁文件“年龄过大”删除它，即使记录的 PID 仍在
运行，长时间 GPU 建库时可能启动第二个写入者。新实现只在 PID 已死亡或锁文件
不可读时回收锁；活 PID 不再因年龄被抢占。后台索引等待上限覆盖全量重建，但
一次搜索最多等待 5 秒：dense 尚未完整时立即使用完整 FTS，避免 MCP 看起来
卡死。

`index_meta.dense_index_complete=1` 是 dense 可见性的提交标记。重建、迁移或
增量补块期间保持未完成状态，MCP/Web/CLI 不会混用部分向量；全部
`search_documents` 都有向量后再原子标记完成。搜索结果中的工具预览最多展示
8 条带 kind 的有界摘要和剩余数量，完整工具摘要与 Agent 内容仍可通过 `read`
读取。

> **2026-11-28 更新**：每个 MCP 启动都会跑一次增量索引（30–90 秒），上面两条规则
> 叠加后，这段时间内每次搜索先空等 5 秒，且整台机器的语义搜索都退化成纯 FTS。
> 现在搜索不再等待后台索引；`dense_index_complete` 只在向量空间本身失效时
> 置 0（dense projection 版本变化、模型维度变化、首次建库），增量补块期间保持
> 1。代价是新 turn 在拿到向量前只有 FTS 一路得分，在 RRF 中略吃亏；被替换的
> 旧 turn 的文档已删除，其残留向量在查询时被丢弃。dense 检索改走内存映射的
> 向量副本（见 `vector_cache.py`），结果与 sqlite-vec 一致。

## 真实库最终验收

2026-07-24 最终对本机 `history.db` 完成 GPU 全量/增量重建：

- 1,547 sessions：Claude 1,169 + Codex 378
- 22,649 turns
- 228,015 tool calls
- 22,649 FTS rows，与 turns 一致
- 192,853 `search_documents`
- 192,853 `vec_documents`
- 文档 ID 与向量 document ID 做集合比对：缺失 0、孤儿 0
- `dense_index_complete=1`
- 第二次执行 embed：`All documents already embedded.`
- 真实库大小 1,634,627,584 bytes（1,558.9 MiB）

针对最后受 Codex namespace 格式影响的 25 个源文件定点重清洗：

- 785 turns / 20,658 tool calls / 0 errors
- unknown 工具从 643 降到 28
- 剩余 unknown：`Monitor` 13、`Workflow` 11、`KillShell` 2、
  `antml:thinking` 1、`SendUserFile` 1
- unknown 摘要非空数为 0
- `list_threads` 46 次全部归为 `mcp`
- `web.run` 31 次全部归为 web 类

对这次新增的 12,864 个最终文档块用 BGE-M3 tokenizer 逐个复验：
最大 510 tokens，超过 512 的为 0。MCP 函数端到端验证：

- hybrid + `source=codex` 返回 3 条有效结果
- 长多关键词 FTS 从原来的假阴性变为正常命中
- 默认 FTS 的结果头同时包含 Claude 与 Codex
- `source=codex` 的结果头全部为 Codex
- `read(verbose=true)` 同时返回 thinking 与 Agent result；测试轮输出约
  81K 字符，compact 约 9.5K 字符

最终 34 项测试全部通过，核心文件 `py_compile` 通过，`git diff --check`
无 whitespace error（仅工作区既有 LF/CRLF 提示）。陈旧的 `indexing.lock`
已按新 PID 规则回收并释放。

隔离迁移演练文件
`C:\tmp\claude-history-migration-019f9007.db`（775,180,288 bytes）尝试清理时
被本地命令策略拒绝，因此仍保留；未使用绕过方式删除。
