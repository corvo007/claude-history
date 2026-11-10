# claude-history

[English](#english) | [中文](#中文)

---

## English

**Your Claude Code, Codex, Antigravity and OpenCode conversations are a gold mine. Stop losing them.**

Claude Code and Codex generate thousands of conversation turns across hundreds of sessions — architecture decisions, debugging breakthroughs, product brainstorms, code reviews. They live in different local formats, mixed with tool traffic and injected runtime context.

claude-history normalizes all available sources into one searchable database. Searches cover all four agents by default, while every result retains its `claude`, `codex`, `antigravity`, or `opencode` provenance.

```
"cross-disciplinary thinking"  →  20 results across 8 sessions, 4 projects, 3 weeks
"Electron security"            →  your security comparison, the Apifox analysis, Linux user discussion
"how we solved the auth bug"   →  the exact session where you debugged JWT refresh logic
```

### Quick Start

**As a Claude Code plugin (recommended):**

```bash
/install-plugin https://github.com/corvo007/claude-history
# Done. Restart Claude Code.
```

**Manual setup:**

```bash
git clone https://github.com/corvo007/claude-history && cd claude-history
uv run python setup.py    # Auto-detects GPU, installs deps, builds index, configures MCP
```

### How It Works

```mermaid
graph LR
    A["~/.claude/projects/**/*.jsonl"] -->|Claude adapter| B["clean.py"]
    X["~/.codex/sessions/**/rollout-*.jsonl"] -->|Codex adapter| B
    B --> C["history.db<br/>sessions + source<br/>turns<br/>tool_calls"]
    C -->|embed.py| E["history.db<br/>+ search_documents<br/>+ vec_documents<br/>+ turns_fts"]
    E -->|search.py<br/>MCP server| D["Unified Hybrid Search<br/>Dense + FTS5<br/>source filter"]
```

#### Cleaning

| Keep | Strip |
|------|-------|
| Your messages | Tool output (Bash stdout, file reads, grep results) |
| Claude/Codex responses | System messages, progress, attachments |
| Thinking/reasoning blocks | Permission modes, queue operations |
| Raw tool name + canonical kind + concise summary | Ordinary tool output and unbounded argument JSON |
| Full agent prompts + results | Runtime/UI injection envelopes |
| Real unanswered user turns | Empty process polls |

Tool summaries are extracted per-tool type:

```mermaid
graph TD
    T["Claude/Codex tool event"] --> N["Shared normalizer"]
    N --> RAW["raw tool_name"]
    N --> K["canonical tool_kind"]
    N --> S["bounded core-argument summary"]
    N --> AG["agent tools: full prompt + full result"]
    N --> U["unknown tools: raw name only"]
```

Codex deferred App/plugin/MCP calls keep their raw function name while the
separate namespace is used to assign `tool_kind=mcp`. Composite `web.run`
calls extract nested search queries and fetch references instead of storing
their full argument payload.

#### Embedding

| | Model | Dim | Chunking |
|--|-------|-----|----------|
| GPU | BGE-M3 FP16 | 1024 | Exact model-tokenizer chunks capped below 512 tokens |
| Apple Silicon (MPS) | BGE-M3 FP16 (PyTorch) | 1024 | Same as GPU; same vector space |
| CPU | jina-v2-base-zh | 768 | Long-context field chunks |

Auto-detects CUDA, then Apple MPS (`uv sync --extra mps`), then falls back to the CPU model.

FTS indexes the complete user, assistant, thinking, agent prompt/result, and
tool-summary fields. Dense search embeds those same fields as separate chunks,
then collapses chunk hits back to the best score per turn. Long reasoning is
fully searchable without giving a long turn extra score merely because it
produced more chunks. Keyword search prefers exact phrases and falls back to
term recall when a multi-term phrase has no hit. Search previews show at most
eight bounded tool summaries; `read` retains the full detail.

#### Hybrid Search

```mermaid
graph LR
    Q["Query"] --> D["Dense Search<br/>BGE-M3 / jina<br/>sqlite-vec"]
    Q --> F["FTS5 Keyword<br/>SQLite built-in"]
    D --> RRF["Reciprocal Rank<br/>Fusion"]
    F --> RRF
    RRF --> R["Ranked<br/>Results"]
```

Semantic search finds related concepts ("authentication issues" → "JWT token refresh"). Keyword search catches exact terms ("Docker" → all Docker mentions). Hybrid combines both for best retrieval quality.

### Usage

#### CLI

```bash
# Search
uv run python search.py search "React Router" -n 20
uv run python search.py search "auth bug" --mode fts          # keyword only, instant
uv run python search.py search "deployment" --project myapp   # filter by project
uv run python search.py search "proxy 403" --source codex      # only Codex
uv run python search.py search "API design" --source cc        # only Claude Code

# Browse
uv run python search.py list
uv run python search.py list --source codex
uv run python search.py read 8afa30f8
uv run python search.py read 8afa30f8 --offset 15 -n 10      # paginate

# Update (incremental)
uv run python clean.py --incremental && uv run python embed.py  # imports all available sources
uv run python clean.py --source-type codex --incremental        # optional single-source import
```

#### MCP Tools

| Tool | Description |
|------|-------------|
| `search(query, mode, limit, project, source)` | Unified hybrid/semantic/keyword search; `source` accepts `claude`/`cc`, `codex`, `antigravity`/`agy`, or `opencode` |
| `read(session, offset, limit, verbose)` | Read turns; `verbose=true` exposes full thinking and agent prompt/result |
| `list_sessions(project, limit, source)` | Browse sessions, optionally by source |

The MCP server incrementally imports all available sources and updates its indexes on startup.

The embedding model is not loaded in the MCP server. Every MCP server, `web.py` and `search.py` share one
embedding service (`embed_service.py`). The first process that needs the model starts the service; it
indexes and embeds queries for all of them, and exits after 10 minutes without requests
(`CLAUDE_HISTORY_EMBEDDER_IDLE` seconds). So many open sessions hold one copy of BGE-M3, about 2–3 GB,
instead of one copy each. If the service cannot start, search falls back to keyword results and says so.
Its log is `embedder.log`.

### Antigravity and OpenCode history import

The default cleaner and MCP startup import all four available agents into the same
history database. This imports their conversations; configuring the MCP server
inside an agent is a separate client-side step.

| Source | Native local storage | Supported format |
|---|---|---|
| Antigravity | `~/.gemini/antigravity/conversations/*.db` | 2.x SQLite with protobuf steps; verified against 2.28.2 |
| OpenCode | `~/.local/share/opencode/opencode.db` | v2 `session_v2/session_message`; v1 `session/message/part` SQLite |

```bash
# Import one agent, or omit --source-type to import all available agents.
uv run python clean.py --source-type antigravity --incremental
uv run python clean.py --source-type opencode --incremental
uv run python embed.py

uv run python search.py search "previous decision" --source antigravity
uv run python search.py search "previous decision" --source opencode
uv run python search.py list --source opencode
```

Use `--antigravity-source DIR` / `--opencode-db FILE` for another location.
OpenCode also honors `OPENCODE_DB` and `XDG_DATA_HOME`. Antigravity titles and
workspace paths are enriched from `conversation_summaries.db` when present;
conversation text always comes from the actual step records.

Both adapters keep full user messages, assistant text, visible reasoning and
subagent prompts/results. They remove system/context injections, compaction
replays, progress/status events, signatures, media blobs, and ordinary tool
outputs. Tool names and selected argument summaries share the existing normalizer.
New session IDs are prefixed with `antigravity:` / `opencode:` to avoid collisions.
SQLite reads use temporary snapshots including WAL data, and never modify the
source database. Per-session fingerprints prevent duplicate imports and needless
vector rebuilding. Source filters apply before retrieval limits, including dense
search. CLI, MCP and WebUI all accept the new sources; the WebUI labels results.

Older Antigravity `.pb` archives and pre-SQLite OpenCode JSON storage are not
supported by these adapters. Unknown schemas/formats fail explicitly rather than
scraping arbitrary strings. Restart an existing MCP connection after upgrading
so it loads the new tool descriptions and source filters.

### Installation

|  | pip packages | Model download | Total |
|--|--|--|--|
| CPU | ~750 MB | ~640 MB | **~1.4 GB** |
| GPU | ~2.7 GB | ~1.1 GB | **~3.8 GB** |

Requires: Python 3.12+, [uv](https://docs.astral.sh/uv/). GPU mode needs NVIDIA GPU with CUDA 12.x driver.

### Database

Single portable `history.db`:

```sql
sessions   (session_id, source, source_path, project, start_time, end_time, title, forked_from_id, ...)
turns      (id, session_id, turn_index, timestamp, user_text, assistant_text, thinking)
tool_calls       (id, turn_id, tool_name, tool_kind, summary, agent_prompt, agent_result, is_error)
search_documents (id, turn_id, field, ordinal, text)
vec_documents    -- sqlite-vec field-chunk vectors
turns_fts        -- complete multi-field FTS5 index, one row per turn
```

### Why Not episodic-memory?

| | episodic-memory | claude-history |
|--|--|--|
| Embedding model | all-MiniLM-L6-v2 (2019, English only) | BGE-M3 (2024, 100+ languages) |
| Long conversation fields | Turn-level truncation | Complete field-aware chunks; no turn-level truncation |
| Chinese support | None | Native (BGE-M3 + jina-v2-base-zh) |
| GPU support | None (CPU ONNX only) | FP16 Tensor Core |
| Search quality | Broken (L2 treated as cosine) | Hybrid RRF (dense + FTS5) |
| Stability | 81 issues, 14GB mem leak, 158GB disk fill | Single-file Python, WAL mode |
| Dependencies | 501 MB node_modules | ~750 MB pip (CPU) |

See the [full design document](docs/plans/2026-04-16-design-doc-en.md).

---

## 中文

**你的 Claude Code、Codex、Antigravity 和 OpenCode 对话是一座金矿，别再让它们沉睡了。**

Claude Code、Codex、Antigravity 和 OpenCode 在数百个会话中产生了成千上万轮对话——架构决策、调试突破、产品脑暴、代码审查。两者分别存储为不同的本地格式，并混有大量工具流量与运行时注入上下文。

claude-history 将四种来源统一清洗进一个可搜索数据库。默认跨两个 agent 检索，同时在每条结果上保留 `claude` 或 `codex` 来源。

```
"跨学科 思维"      →  8 个会话、4 个项目、跨 3 周的 20 条结果
"Electron 安全"    →  你的安全对比、Apifox 分析、Linux 用户讨论
"上次怎么解决的"    →  精确定位到调试 JWT 刷新逻辑的那次对话
```

### Antigravity / OpenCode 历史导入

默认清洗和 MCP 启动会合并四个 agent 的本地记录。可以用
`--source-type antigravity` 或 `--source-type opencode` 单独导入，再运行
`embed.py` 更新索引；检索和会话列表支持同名 `source` 筛选，Antigravity 也接受
`agy`。WebUI 增加 agent 筛选和来源标签。

保留完整对话、可见思考和子代理提示/结果，去除系统注入、压缩重放、进度通知、签名、
媒体二进制与普通工具输出。读取包含 WAL 的临时快照，原数据库不作修改；按会话指纹
增量更新。Antigravity 已验证本机 2.28.2 的 SQLite/protobuf 格式，OpenCode 支持
v2 和 v1 的 SQLite 消息结构。更早的 Antigravity `.pb` 与 OpenCode JSON 存储暂未支持。
已有 MCP 连接需要重新连接，才能加载新增来源说明和筛选选项。

### 快速开始

**作为 Claude Code 插件安装（推荐）：**

```bash
/install-plugin <repo-url>
# 完成。重启 Claude Code 即可。
```

**手动安装：**

```bash
git clone https://github.com/corvo007/claude-history && cd claude-history
uv run python setup.py    # 自动检测 GPU、安装依赖、构建索引、配置 MCP
```

### 工作原理

```mermaid
graph LR
    A["~/.claude/projects/**/*.jsonl"] -->|Claude 适配器| B["clean.py"]
    X["~/.codex/sessions/**/rollout-*.jsonl"] -->|Codex 适配器| B
    B --> C["history.db<br/>sessions + source<br/>turns<br/>tool_calls"]
    C -->|embed.py| E["history.db<br/>+ search_documents<br/>+ vec_documents 向量<br/>+ turns_fts 全文"]
    E -->|search.py<br/>MCP server| D["统一混合搜索<br/>语义 + 关键词<br/>来源过滤"]
```

#### 清洗策略

| 保留 | 剥离 |
|------|------|
| 你的消息 | 工具输出（Bash stdout、文件内容、搜索结果）|
| Claude/Codex 的回复 | 系统消息、进度、附件 |
| 推理/思考过程 | 权限模式、队列操作 |
| 原始工具名 + 规范 kind + 精简摘要 | 普通工具输出和无界参数 JSON |
| 完整 Agent prompt + 返回结果 | 运行时/UI 注入外壳 |
| 真实但尚未回答的用户轮次 | 空进程轮询 |

按工具类型提取摘要：

```mermaid
graph TD
    T["Claude/Codex 工具事件"] --> N["共享归一化层"]
    N --> RAW["原始 tool_name"]
    N --> K["规范 tool_kind"]
    N --> S["有界核心参数摘要"]
    N --> AG["Agent：完整 prompt + 完整结果"]
    N --> U["未知工具：仅原始名"]
```

Codex 的 deferred App/plugin/MCP 调用保留原始函数名，同时用独立 namespace
归类为 `tool_kind=mcp`。复合 `web.run` 调用会从嵌套结构提取搜索词与抓取引用，
不会保存完整参数载荷。

#### 嵌入模型

| | 模型 | 维度 | 分块 |
|--|------|------|------|
| GPU | BGE-M3 FP16 | 1024 | 用模型自己的 tokenizer 精确分块，低于 512 tokens |
| Apple Silicon (MPS) | BGE-M3 FP16 (PyTorch) | 1024 | 与 GPU 相同，同一向量空间 |
| CPU | jina-v2-base-zh | 768 | 长上下文字段分块 |

自动检测 CUDA，其次 Apple MPS（`uv sync --extra mps`），都没有时回退到 CPU 模型。

FTS 完整索引用户、助手、thinking、Agent prompt/result 和工具摘要。
语义搜索把同一批字段分别分块嵌入，再把块命中折叠为每个 turn 的最佳分数；
长推理不会被截断，也不会因为块数更多而重复加分。关键词搜索优先精确短语，
多词短语零命中时退回分词召回。搜索预览最多显示 8 条有界工具摘要，`read`
仍可读取完整细节。

#### 混合搜索

```mermaid
graph LR
    Q["查询"] --> D["语义搜索<br/>BGE-M3 / jina<br/>sqlite-vec"]
    Q --> F["关键词搜索<br/>FTS5<br/>SQLite 内置"]
    D --> RRF["倒数排名<br/>融合 RRF"]
    F --> RRF
    RRF --> R["排序<br/>结果"]
```

语义搜索找到相关概念（"认证问题" → "JWT token 刷新"）。关键词搜索捕获精确匹配（"Docker" → 所有提到 Docker 的地方）。混合模式结合两者，检索质量最佳。

### 使用方法

#### 命令行

```bash
# 搜索
uv run python search.py search "跨学科 思维" -n 20
uv run python search.py search "React Router" --mode fts          # 纯关键词，秒出
uv run python search.py search "部署方案" --project paper-qa-ui   # 按项目过滤
uv run python search.py search "代理 403" --source codex           # 仅 Codex
uv run python search.py search "API 设计" --source cc              # 仅 Claude Code

# 浏览
uv run python search.py list
uv run python search.py list --source codex
uv run python search.py read 8afa30f8
uv run python search.py read 8afa30f8 --offset 15 -n 10          # 翻页

# 增量更新
uv run python clean.py --incremental && uv run python embed.py  # 默认导入两种来源
uv run python clean.py --source-type codex --incremental        # 可选：只导入 Codex
```

#### MCP 工具（Claude 自动调用）

| 工具 | 说明 |
|------|------|
| `search(query, mode, limit, project, source)` | 统一混合/语义/关键词搜索；`source` 可用 `claude`、`cc`、`codex` |
| `read(session, offset, limit, verbose)` | 读取对话；`verbose=true` 返回完整 thinking 和 Agent prompt/result |
| `list_sessions(project, limit, source)` | 浏览会话列表，可按来源过滤 |

MCP server 启动时自动增量导入两种来源并更新索引，无需手动维护。

MCP server 自己不加载嵌入模型。所有 MCP server、`web.py` 和 `search.py` 共用一个嵌入服务（`embed_service.py`）：
第一个需要模型的进程负责启动它，之后由它统一做索引和查询向量；连续 10 分钟没有请求就退出（秒数可用
`CLAUDE_HISTORY_EMBEDDER_IDLE` 调整）。所以开再多会话，内存里也只有一份 BGE-M3（约 2–3 GB），而不是每个会话
各一份。服务起不来时，搜索退回关键词检索，并在结果里注明。日志在 `embedder.log`。

### 安装细节

|  | pip 依赖 | 模型下载 | 合计 |
|--|---------|---------|------|
| CPU | ~750 MB | ~640 MB | **~1.4 GB** |
| GPU | ~2.7 GB | ~1.1 GB | **~3.8 GB** |

需要：Python 3.12+、[uv](https://docs.astral.sh/uv/)。GPU 模式需要 NVIDIA GPU + CUDA 12.x 驱动。

### 数据库

单文件 `history.db`，可移植、可备份、任何 SQLite 客户端可查：

```sql
sessions   (session_id, source, source_path, project, start_time, end_time, title, forked_from_id, ...)
turns      (id, session_id, turn_index, timestamp, user_text, assistant_text, thinking)
tool_calls       (id, turn_id, tool_name, tool_kind, summary, agent_prompt, agent_result, is_error)
search_documents (id, turn_id, field, ordinal, text)
vec_documents    -- sqlite-vec 字段分块向量
turns_fts        -- 每个 turn 一行的完整多字段 FTS5 索引
```

### 为什么不用 episodic-memory？

| | episodic-memory | claude-history |
|--|--|--|
| 嵌入模型 | all-MiniLM-L6-v2（2019，仅英文）| BGE-M3（2024，100+ 语言）|
| 长对话字段 | turn 级截断 | 完整字段分块，无 turn 级截断 |
| 中文支持 | 无 | 原生（BGE-M3 + jina-v2-base-zh）|
| GPU 支持 | 无（仅 CPU ONNX）| FP16 Tensor Core |
| 搜索质量 | 有 bug（L2 当 cosine 用）| 混合 RRF（语义 + 关键词）|
| 稳定性 | 81 个 issue，14GB 内存泄漏，158GB 磁盘填满 | 单文件 Python，WAL 模式 |
| 依赖体积 | 501 MB node_modules | ~750 MB pip（CPU）|

详见[完整设计文档](docs/plans/2026-04-16-claude-history-cleaner.md)。
