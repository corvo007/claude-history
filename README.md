# claude-history

[中文](#中文) | [English](#english)

面向 10 款主流 AI 编程代理（**Claude Code**、**Codex**、**Antigravity**、**OpenCode**、**Gemini CLI**、**Cursor**、**GitHub Copilot**、**Cline**、**Roo Code**、**Kilo Code**）的本地统一对话历史混合检索工具，支持 **Windows / macOS / Linux**。

---

## 中文

AI 编程代理会在大量会话中沉淀架构决策、调试过程、方案权衡与代码评审记录。不同工具各自采用独立的本地存储格式，并夹杂大量工具标准输出、文件内容和运行时注入外壳，跨项目或跨工具回溯非常困难。

`claude-history` 将 10 款主流编程代理的本地历史统一清洗进单个可移植 SQLite 数据库（`history.db`），提供语义 + 关键词混合检索，并支持 **MCP**、**Web UI** 和 **CLI** 三种访问方式。检索默认覆盖全部来源，同时在每条结果上保留原始 `source` 来源标记。

### 核心特性

- **10 端统一索引**：自动发现并导入 Claude Code、Codex、Antigravity、OpenCode、Gemini CLI、Cursor、GitHub Copilot（VS Code）、Cline、Roo Code 与 Kilo Code；按会话指纹或文件状态增量更新，SQLite 来源通过包含 WAL 的只读临时快照读取，不修改原库。
- **跨平台支持（Windows / macOS / Linux）**：统一使用 Python 3.12+ 与 `uv`，自动匹配 CUDA（Windows/Linux）、Apple Silicon MPS（macOS）与 CPU 后端；`history.db` 单文件可跨平台迁移复用。
- **高信噪比清洗**：保留用户提问、助手回复、思考过程、子代理完整 prompt/结果与规范化工具摘要；剥离工具 stdout、文件内容、压缩重放与运行时注入。
- **混合检索（Dense + FTS5 + RRF）**：按字段精确分块，不对长轮次截断，也不因块数更多而重复加分；融合密集向量检索（CUDA/MPS 用 `BGE-M3`，CPU 回退 `jina-v2-base-zh`）与 SQLite FTS5。
- **内存映射向量缓存**：在 `sqlite-vec` 旁维护扁平 float32 向量缓存，通过 `mmap` + numpy BLAS 矩阵乘完成语义检索（约 25 万块场景下约 15 ms，原暴力扫描需 1–15 秒），且后台索引期间不阻塞语义查询。
- **共享嵌入服务**：所有 MCP server、Web UI 与 CLI 共用一个按需拉起的 `embed_service.py` 进程，空闲 10 分钟自动退出。每个 MCP 进程常驻约 80 MB，避免多会话各自加载 2–3 GB 模型。
- **MCP + Web UI + CLI**：MCP 启动时自动后台增量索引；内置预构建的 Vue 3 Web UI（`web.py`）与命令行工具（`search.py`）。

### 快速开始

#### 1. 作为 Claude Code 插件安装（Claude Code 推荐）

```bash
/install-plugin https://github.com/corvo007/claude-history
# 重启 Claude Code 即可生效
```

#### 2. 手动安装（适用于 Windows / macOS / Linux 与全部客户端）

```bash
git clone https://github.com/corvo007/claude-history && cd claude-history
uv run python setup.py    # 自动检测 CUDA/MPS/CPU、安装依赖、构建索引并配置 Claude Code MCP
```

`setup.py` 支持 `--cpu`（强制使用 CPU 模型）和 `--skip-index`（跳过初始建库）。

#### 3. 接入其他 MCP 客户端

完成 `setup.py` 后，将任意支持 MCP 的客户端指向虚拟环境中的 Python（macOS / Linux 为 `.venv/bin/python`，Windows 为 `.venv\Scripts\python.exe`）与 `mcp_server.py` 即可。

**Claude Code（命令行）：**

```bash
claude mcp add --scope user claude-history \
  --env CLAUDE_HISTORY_DB=/path/to/claude-history/history.db \
  -- /path/to/claude-history/.venv/bin/python /path/to/claude-history/mcp_server.py
```

**Codex（`~/.codex/config.toml`）：**

```toml
[mcp_servers.claude-history]
command = "/path/to/claude-history/.venv/bin/python"
args = ["/path/to/claude-history/mcp_server.py"]
startup_timeout_sec = 120

[mcp_servers.claude-history.env]
CLAUDE_HISTORY_DB = "/path/to/claude-history/history.db"
```

**Antigravity / OpenCode / 通用 MCP JSON：**

```json
{
  "mcpServers": {
    "claude-history": {
      "command": "/path/to/claude-history/.venv/bin/python",
      "args": ["/path/to/claude-history/mcp_server.py"],
      "env": {
        "CLAUDE_HISTORY_DB": "/path/to/claude-history/history.db"
      }
    }
  }
}
```

### 支持的数据来源

默认清洗与 MCP 启动会自动扫描并导入本机可用的全部来源。

| 来源 | 默认本地路径 | 支持格式 | `source` 筛选值 |
|---|---|---|---|
| Claude Code | `~/.claude/projects/**/*.jsonl` | 会话 JSONL 转录 | `claude`、`cc` |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl` | Rollout JSONL（可选 `state_*.sqlite` 补充标题） | `codex` |
| Antigravity | `~/.gemini/antigravity/conversations/*.db` | 2.x SQLite + protobuf 步骤（已在 2.28.2 验证） | `antigravity`、`agy` |
| OpenCode | `~/.local/share/opencode/opencode.db` | v2（`session_v2`/`session_message`）与 v1 SQLite | `opencode` |
| Gemini CLI | `~/.gemini/tmp/*/chats/session-*.{jsonl,json}` | 追加 JSONL（`$patch`/`$set`/`$rewindTo`）与旧版 JSON | `gemini`、`gemini-cli` |
| Cursor | `Cursor/User/globalStorage/state.vscdb` | `cursorDiskKV`（`composerData:*` + `bubbleId:*:*`） | `cursor` |
| GitHub Copilot | `Code/User/{workspaceStorage/*/chatSessions,globalStorage/emptyWindowChatSessions}` | VS Code JSONL 变更日志（`kind: 0/1/2`）与旧版 JSON | `copilot`、`github-copilot` |
| Cline | `<IDE>/User/globalStorage/saoudrizwan.claude-dev/tasks/*` | `api_conversation_history.json` + `state/taskHistory.json` | `cline` |
| Roo Code | `<IDE>/User/globalStorage/rooveterinaryinc.roo-cline/tasks/*` | `api_conversation_history.json` + `state/taskHistory.json` | `roo`、`roo-code` |
| Kilo Code | `<IDE>/User/globalStorage/kilocode.kilo-code/tasks/*` | `api_conversation_history.json` + `state/taskHistory.json` | `kilo`、`kilo-code` |

可通过 `--source`、`--codex-source`、`--codex-state-db`、`--antigravity-source`、`--opencode-db`、`--gemini-source`、`--cursor-db`、`--copilot-source`、`--cline-source`、`--roo-source`、`--kilo-source` 覆盖默认路径（亦支持 `OPENCODE_DB`、`GEMINI_CLI_HOME`、`CURSOR_STATE_DB`、`COPILOT_CHAT_DIR` 等环境变量）。

早期的 Antigravity `.pb` 归档与 SQLite 之前的 OpenCode JSON 存储暂不支持；Windsurf Cascade 本地 `.pb` 为按 UUID 加密文件、Amp 会话存放在云端，均未纳入离线直读范围。

### 架构与原理

```mermaid
graph LR
    CC["~/.claude/projects/**/*.jsonl"] --> CL["clean.py"]
    CX["~/.codex/sessions/**/rollout-*.jsonl"] --> CL
    AG["~/.gemini/antigravity/conversations/*.db"] --> CL
    OC["~/.local/share/opencode/opencode.db"] --> CL
    CL --> DB["history.db<br/>sessions + turns + tool_calls"]
    DB -->|embed.py / embed_service.py| IDX["history.db<br/>search_documents + vec_documents + turns_fts<br/>+ mmap 向量缓存"]
    IDX --> SRV["混合检索（RRF）<br/>MCP · Web UI · CLI"]
```

#### 清洗与工具归一化

| 保留 | 剥离 |
|---|---|
| 用户消息（含尚未回答的真实提问） | 工具输出（Bash stdout、文件内容、搜索结果） |
| 助手回复 | 系统消息、进度通知、附件 |
| 推理 / 思考过程 | 压缩重放、签名、媒体二进制 |
| 原始工具名 + 规范 `tool_kind` + 有界摘要 | 无界参数 JSON 与空进程轮询 |
| 完整子代理 prompt 与返回结果 | 运行时 / UI 注入外壳 |

Codex 的 deferred App/plugin/MCP 调用保留原始函数名，并按命名空间归类为 `tool_kind=mcp`。复合 `web.run` 调用仅提取嵌套搜索词与抓取引用，不保存完整载荷。

#### 嵌入模型与共享服务

| 平台与硬件 | 模型 | 维度 | 说明 |
|---|---|---|---|
| Windows / Linux + NVIDIA GPU（CUDA 12.x） | `BGE-M3` FP16（ONNX） | 1024 | 按模型 tokenizer 精确分块（< 512 tokens） |
| macOS Apple Silicon（MPS） | `BGE-M3` FP16（PyTorch） | 1024 | 与 CUDA 处于同一向量空间，可跨平台迁移复用 |
| Windows / macOS / Linux（CPU 回退） | `jina-v2-base-zh` | 768 | 长上下文字段分块 |

`setup.py` 与 `bootstrap.py` 自动按 CUDA（`--extra gpu`）→ Apple Silicon（`--extra mps`）→ CPU 的顺序选择后端。

FTS5 完整索引用户、助手、思考过程、子代理 prompt/结果与工具摘要。语义检索对同一批字段分别分块嵌入，再将块命中折叠为每轮对话的最佳得分，长思考过程可完整检索且不产生长度偏置。关键词搜索优先精确短语匹配，多词短语无命中时回退至分词召回。

嵌入模型运行于单个共享本地服务（`embed_service.py`），监听 `127.0.0.1` 随机端口并通过 `embedder.json`（权限 `600`）中的随机令牌鉴权。首个需要模型的进程自动拉起该服务，连续 10 分钟无请求自动退出（可通过 `CLAUDE_HISTORY_EMBEDDER_IDLE` 调整秒数）。服务不可用时，检索自动回退至 FTS5 并在结果中注明。

#### 内存映射向量缓存

`vec_documents` 仍作为 SQLite 中的真值表。`vector_cache.py` 在同目录维护一份扁平 float32 缓存文件（`history.db-vectors-<token>`），与 `index_meta` 在同一事务中提交。查询通过 `mmap` 与 numpy BLAS 矩阵乘完成，25 万块规模下耗时约 15 ms，后台增量索引期间仍可正常执行语义检索。压缩时写入新令牌文件而非原地覆盖，避免 Windows 下文件映射占用冲突。

### 使用方式

#### Web UI

仓库内已包含预构建的 Vue 3 前端（`web_dist/`）：

```bash
uv run uvicorn web:app --host 127.0.0.1 --port 8765
# 浏览器打开 http://127.0.0.1:8765
```

支持混合/语义/关键词搜索、按来源与项目筛选、会话列表浏览以及完整轮次与工具调用展开。前端开发模式：

```bash
cd web && npm install && npm run dev
```

#### 命令行

```bash
# 搜索
uv run python search.py search "React Router" -n 20
uv run python search.py search "认证问题" --mode fts             # 纯关键词检索
uv run python search.py search "部署方案" --project myapp        # 按项目过滤
uv run python search.py search "代理 403" --source codex         # 仅 Codex
uv run python search.py search "API 设计" --source cc            # 仅 Claude Code
uv run python search.py search "迁移方案" --source antigravity   # 仅 Antigravity
uv run python search.py search "重构" --source opencode          # 仅 OpenCode

# 浏览与阅读
uv run python search.py list
uv run python search.py list --source opencode
uv run python search.py read <session-id>
uv run python search.py read <session-id> --offset 15 -n 10

# 增量更新
uv run python clean.py --incremental && uv run python embed.py
uv run python clean.py --source-type codex --incremental
```

#### MCP 工具

| 工具 | 说明 |
|---|---|
| `search(query, mode, limit, project, source)` | 统一混合/语义/关键词检索；`source` 支持上述全部 10 个来源及别名 |
| `read(session, offset, limit, verbose)` | 读取指定会话轮次；`verbose=true` 返回完整思考过程与子代理 prompt/结果 |
| `list_sessions(project, limit, source)` | 浏览会话列表，可按项目或来源筛选 |

MCP server 启动时会在后台自动增量导入全部可用来源并更新索引。

### 平台支持与磁盘占用

支持 **Windows**、**macOS**（Apple Silicon 与 Intel）与 **Linux**，需要 Python 3.12+ 与 [uv](https://docs.astral.sh/uv/)。NVIDIA GPU 模式需要 CUDA 12.x 驱动。

| 模式 | 适用平台 | Python 依赖 | 模型下载 | 合计 |
|---|---|---|---|---|
| CPU | Windows / macOS / Linux | ~750 MB | ~640 MB | **~1.4 GB** |
| CUDA GPU | Windows / Linux（NVIDIA） | ~2.7 GB | ~1.1 GB | **~3.8 GB** |
| Apple Silicon（MPS） | macOS（arm64） | ~2.0 GB | ~2.2 GB | **~4.2 GB** |

### 数据库结构

单文件 `history.db`（SQLite WAL 模式）：

```sql
sessions         (session_id, source, source_path, project, start_time, end_time, title, forked_from_id, ...)
turns            (id, session_id, turn_index, timestamp, user_text, assistant_text, thinking)
tool_calls       (id, turn_id, tool_name, tool_kind, summary, agent_prompt, agent_result, is_error)
search_documents (id, turn_id, field, ordinal, text)
vec_documents    -- sqlite-vec 字段分块向量
turns_fts        -- 每轮一行的多字段 FTS5 索引
```

### 与 episodic-memory 对比

| | episodic-memory | claude-history |
|---|---|---|
| 支持代理 | 仅 Claude Code | 10 款主流代理（Claude Code、Codex、Antigravity、OpenCode、Gemini CLI、Cursor、Copilot、Cline、Roo Code、Kilo Code） |
| 嵌入模型 | `all-MiniLM-L6-v2`（2019，仅英文） | `BGE-M3`（100+ 语言）/ `jina-v2-base-zh` |
| 长轮次处理 | 轮次级截断 | 字段级分块，不截断长轮次 |
| 硬件加速 | 仅 CPU ONNX | CUDA FP16 / Apple MPS FP16 / CPU |
| 检索方式 | 纯向量 | 混合 RRF（mmap BLAS 向量 + FTS5） |
| 多会话内存 | 每进程独立加载模型 | 单机共享按需嵌入服务（每 MCP 约 80 MB） |

更多架构与设计演进记录见 [docs/plans/](docs/plans/)（可从[设计文档](docs/plans/2026-04-16-claude-history-cleaner.md)开始）。

### 社区与开源协议

- 社区交流与反馈：[LINUX DO](https://linux.do)
- 开源协议：[MIT](LICENSE)

---

## English

Unified local hybrid search across 10 AI coding agents (**Claude Code**, **Codex**, **Antigravity**, **OpenCode**, **Gemini CLI**, **Cursor**, **GitHub Copilot**, **Cline**, **Roo Code**, **Kilo Code**) on **Windows, macOS, and Linux**.

AI coding agents accumulate thousands of conversation turns across sessions: architecture decisions, debugging paths, design trade-offs, and code reviews. Each agent stores its history in a different local format mixed with tool stdout, file dumps, and runtime context envelopes.

`claude-history` normalizes all 10 sources into a single portable SQLite database (`history.db`) with semantic + keyword hybrid search, accessible via **MCP**, **Web UI**, and **CLI**. Searches span all available agents by default while preserving each result's original `source` provenance.

### Highlights

- **Ten agents, one index**: Automatically discovers and imports Claude Code, Codex, Antigravity, OpenCode, Gemini CLI, Cursor, GitHub Copilot (VS Code), Cline, Roo Code, and Kilo Code using incremental updates and read-only WAL-aware snapshots.
- **Cross-platform (Windows / macOS / Linux)**: Built on Python 3.12+ and `uv`, auto-selecting CUDA (Windows/Linux), Apple Silicon MPS (macOS), or CPU; `history.db` is portable across operating systems.
- **Signal-focused cleaning**: Preserves user prompts, assistant replies, thinking/reasoning blocks, full subagent prompts/results, and normalized tool summaries; strips tool stdout, file contents, compaction replays, and runtime injections.
- **Hybrid retrieval (Dense + FTS5 + RRF)**: Field-aware chunking without turn-level truncation, paired with Reciprocal Rank Fusion over dense embeddings (`BGE-M3` on CUDA/MPS, `jina-v2-base-zh` on CPU) and SQLite FTS5.
- **Memory-mapped vector cache**: Serves dense queries via a memory-mapped float32 copy and BLAS matrix multiplication (~15 ms on ~250k chunks vs. 1–15 s with brute-force `sqlite-vec`), keeping semantic search available while background indexing runs.
- **Shared embedding service**: All MCP servers, the Web UI, and the CLI share a single on-demand `embed_service.py` process (auto-exits after 10 minutes idle). Each MCP server stays at ~80 MB instead of loading its own 2–3 GB model copy.
- **MCP + Web UI + CLI**: Auto-indexes on MCP startup, ships with a pre-built Vue 3 Web UI (`web.py`), and includes a fast CLI (`search.py`).

### Quick Start

#### 1. As a Claude Code plugin (recommended for Claude Code)

```bash
/install-plugin https://github.com/corvo007/claude-history
# Restart Claude Code to activate.
```

#### 2. Manual setup (Windows / macOS / Linux, all clients)

```bash
git clone https://github.com/corvo007/claude-history && cd claude-history
uv run python setup.py    # Detects CUDA/MPS/CPU, installs deps, builds index, configures Claude Code MCP
```

`setup.py` supports `--cpu` (force CPU model) and `--skip-index` (skip initial indexing).

#### 3. Connect other MCP clients

After running `setup.py`, point any MCP-compatible client at `.venv/bin/python` (macOS/Linux) or `.venv\Scripts\python.exe` (Windows) and `mcp_server.py`.

**Claude Code (CLI):**

```bash
claude mcp add --scope user claude-history \
  --env CLAUDE_HISTORY_DB=/path/to/claude-history/history.db \
  -- /path/to/claude-history/.venv/bin/python /path/to/claude-history/mcp_server.py
```

**Codex (`~/.codex/config.toml`):**

```toml
[mcp_servers.claude-history]
command = "/path/to/claude-history/.venv/bin/python"
args = ["/path/to/claude-history/mcp_server.py"]
startup_timeout_sec = 120

[mcp_servers.claude-history.env]
CLAUDE_HISTORY_DB = "/path/to/claude-history/history.db"
```

**Antigravity / OpenCode / generic MCP JSON:**

```json
{
  "mcpServers": {
    "claude-history": {
      "command": "/path/to/claude-history/.venv/bin/python",
      "args": ["/path/to/claude-history/mcp_server.py"],
      "env": {
        "CLAUDE_HISTORY_DB": "/path/to/claude-history/history.db"
      }
    }
  }
}
```

### Supported Sources

Default cleaning and MCP startup automatically import every available source on the machine.

| Source | Default local storage | Supported format | `source` filter |
|---|---|---|---|
| Claude Code | `~/.claude/projects/**/*.jsonl` | Session JSONL transcripts | `claude`, `cc` |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl` | Rollout JSONL (+ optional `state_*.sqlite` for titles) | `codex` |
| Antigravity | `~/.gemini/antigravity/conversations/*.db` | 2.x SQLite with protobuf steps (verified on 2.28.2) | `antigravity`, `agy` |
| OpenCode | `~/.local/share/opencode/opencode.db` | v2 (`session_v2`/`session_message`) and v1 SQLite | `opencode` |
| Gemini CLI | `~/.gemini/tmp/*/chats/session-*.{jsonl,json}` | Append-only JSONL (`$patch`/`$set`/`$rewindTo`) and legacy JSON | `gemini`, `gemini-cli` |
| Cursor | `Cursor/User/globalStorage/state.vscdb` | `cursorDiskKV` (`composerData:*` + `bubbleId:*:*`) | `cursor` |
| GitHub Copilot | `Code/User/{workspaceStorage/*/chatSessions,globalStorage/emptyWindowChatSessions}` | VS Code JSONL mutation logs (`kind: 0/1/2`) and legacy JSON | `copilot`, `github-copilot` |
| Cline | `<IDE>/User/globalStorage/saoudrizwan.claude-dev/tasks/*` | `api_conversation_history.json` + `state/taskHistory.json` | `cline` |
| Roo Code | `<IDE>/User/globalStorage/rooveterinaryinc.roo-cline/tasks/*` | `api_conversation_history.json` + `state/taskHistory.json` | `roo`, `roo-code` |
| Kilo Code | `<IDE>/User/globalStorage/kilocode.kilo-code/tasks/*` | `api_conversation_history.json` + `state/taskHistory.json` | `kilo`, `kilo-code` |

Override default locations with `--source`, `--codex-source`, `--codex-state-db`, `--antigravity-source`, `--opencode-db`, `--gemini-source`, `--cursor-db`, `--copilot-source`, `--cline-source`, `--roo-source`, or `--kilo-source` (also honors `OPENCODE_DB`, `GEMINI_CLI_HOME`, `CURSOR_STATE_DB`, and `COPILOT_CHAT_DIR`).

SQLite sources are read from WAL-aware temporary snapshots without modifying the original files. Older Antigravity `.pb` archives and pre-SQLite OpenCode JSON storage are not supported; Windsurf Cascade local `.pb` files are per-UUID encrypted and Amp stores threads in the cloud, so neither is read offline.

### Architecture

```mermaid
graph LR
    CC["~/.claude/projects/**/*.jsonl"] --> CL["clean.py"]
    CX["~/.codex/sessions/**/rollout-*.jsonl"] --> CL
    AG["~/.gemini/antigravity/conversations/*.db"] --> CL
    OC["~/.local/share/opencode/opencode.db"] --> CL
    CL --> DB["history.db<br/>sessions + turns + tool_calls"]
    DB -->|embed.py / embed_service.py| IDX["history.db<br/>search_documents + vec_documents + turns_fts<br/>+ mmap vector cache"]
    IDX --> SRV["Hybrid Search (RRF)<br/>MCP · Web UI · CLI"]
```

#### Cleaning & Tool Normalization

| Keep | Strip |
|---|---|
| User messages (including unanswered turns) | Tool output (Bash stdout, file contents, grep dumps) |
| Assistant responses | System messages, progress events, attachments |
| Thinking / reasoning blocks | Compaction replays, signatures, media blobs |
| Raw tool name + canonical `tool_kind` + bounded summary | Unbounded argument JSON and empty process polls |
| Full subagent prompts + results | Runtime / UI injection envelopes |

Codex deferred App/plugin/MCP calls retain their raw function name and use their namespace to classify `tool_kind=mcp`. Composite `web.run` calls extract nested search queries and fetch references instead of storing the full payload.

#### Embedding Models & Shared Service

| Platform & Hardware | Model | Dim | Notes |
|---|---|---|---|
| Windows / Linux + NVIDIA GPU (CUDA 12.x) | `BGE-M3` FP16 (ONNX) | 1024 | Exact model-tokenizer chunks (< 512 tokens) |
| macOS Apple Silicon (MPS) | `BGE-M3` FP16 (PyTorch) | 1024 | Identical vector space to CUDA (cross-platform portable) |
| Windows / macOS / Linux (CPU fallback) | `jina-v2-base-zh` | 768 | Long-context field chunks |

`setup.py` and `bootstrap.py` auto-detect CUDA (`--extra gpu`), then Apple Silicon (`--extra mps`), falling back to CPU.

FTS5 indexes complete user, assistant, thinking, subagent prompt/result, and tool-summary fields. Dense search embeds those same fields as separate chunks and collapses chunk hits to the best score per turn, so long reasoning blocks remain searchable without length bias. Keyword search prefers exact phrases and falls back to term recall when a multi-term phrase has no hit.

The embedding model runs inside a single shared process (`embed_service.py`) listening on `127.0.0.1` with a per-launch token (`embedder.json`, mode `600`). The first process that needs embeddings spawns it; after 10 minutes idle (`CLAUDE_HISTORY_EMBEDDER_IDLE` seconds), it exits cleanly. If the service is unavailable, search falls back to FTS5 and notes the fallback in the output.

#### Memory-Mapped Vector Cache

`vec_documents` remains the source of truth in SQLite. Alongside it, `vector_cache.py` maintains a flat memory-mapped float32 cache (`history.db-vectors-<token>`) updated transactionally with `index_meta`. Dense queries run as a single BLAS matrix multiplication over the mapped pages (~15 ms on ~250k chunks), and readers continue serving dense results while background indexing appends new vectors. Compaction writes a new token file instead of replacing in place, avoiding mapped-file replacement locks on Windows.

### Usage

#### Web UI

A pre-built Vue 3 interface is bundled in `web_dist/`:

```bash
uv run uvicorn web:app --host 127.0.0.1 --port 8765
# Open http://127.0.0.1:8765
```

Supports hybrid/semantic/keyword search, source and project filtering, session browsing, and full turn/tool inspection. To develop the frontend:

```bash
cd web && npm install && npm run dev
```

#### CLI

```bash
# Search
uv run python search.py search "React Router" -n 20
uv run python search.py search "auth bug" --mode fts            # keyword only
uv run python search.py search "deployment" --project myapp     # filter by project
uv run python search.py search "proxy 403" --source codex       # filter by source
uv run python search.py search "API design" --source cc         # Claude Code only
uv run python search.py search "migration" --source antigravity
uv run python search.py search "refactor" --source opencode

# Browse & read
uv run python search.py list
uv run python search.py list --source opencode
uv run python search.py read <session-id>
uv run python search.py read <session-id> --offset 15 -n 10

# Incremental update
uv run python clean.py --incremental && uv run python embed.py
uv run python clean.py --source-type codex --incremental
```

#### MCP Tools

| Tool | Description |
|---|---|
| `search(query, mode, limit, project, source)` | Unified hybrid/semantic/keyword search across all 10 sources and aliases |
| `read(session, offset, limit, verbose)` | Read turns from a session; `verbose=true` includes full thinking and subagent prompt/result |
| `list_sessions(project, limit, source)` | Browse sessions, optionally filtered by project or source |

The MCP server incrementally imports all available sources and updates indexes in the background on startup.

### Platform Support & Footprint

Supports **Windows**, **macOS** (Apple Silicon & Intel), and **Linux**. Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/). NVIDIA GPU mode requires CUDA 12.x drivers.

| Mode | Platforms | Python packages | Model download | Total |
|---|---|---|---|---|
| CPU | Windows / macOS / Linux | ~750 MB | ~640 MB | **~1.4 GB** |
| CUDA GPU | Windows / Linux (NVIDIA) | ~2.7 GB | ~1.1 GB | **~3.8 GB** |
| Apple Silicon (MPS) | macOS (arm64) | ~2.0 GB | ~2.2 GB | **~4.2 GB** |

### Database Schema

Single portable `history.db` (SQLite WAL mode):

```sql
sessions         (session_id, source, source_path, project, start_time, end_time, title, forked_from_id, ...)
turns            (id, session_id, turn_index, timestamp, user_text, assistant_text, thinking)
tool_calls       (id, turn_id, tool_name, tool_kind, summary, agent_prompt, agent_result, is_error)
search_documents (id, turn_id, field, ordinal, text)
vec_documents    -- sqlite-vec field-chunk vectors
turns_fts        -- multi-field FTS5 index, one row per turn
```

### Comparison with episodic-memory

| | episodic-memory | claude-history |
|---|---|---|
| Supported agents | Claude Code only | 10 agents (Claude Code, Codex, Antigravity, OpenCode, Gemini CLI, Cursor, Copilot, Cline, Roo Code, Kilo Code) |
| Embedding model | `all-MiniLM-L6-v2` (2019, English) | `BGE-M3` (100+ languages) / `jina-v2-base-zh` |
| Long turns | Turn-level truncation | Field-aware chunking without turn truncation |
| Hardware acceleration | CPU ONNX only | CUDA FP16 / Apple MPS FP16 / CPU |
| Retrieval | Dense only | Hybrid RRF (mmap BLAS dense + FTS5) |
| Multi-session memory | Model loaded per process | Shared on-demand embedding service (~80 MB per MCP) |

Further architecture notes are in [docs/plans/](docs/plans/) (start with the [design doc](docs/plans/2026-04-16-design-doc-en.md)).

### Community & License

- Community discussion: [LINUX DO](https://linux.do)
- License: [MIT](LICENSE)
