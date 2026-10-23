# claude-history 竞品分析与设计定位

> 日期：2026-04-18
> 状态：调研完成
> 前置依赖：docs/plans/2026-04-16-design-doc-en.md

## 1. 问题定义

claude-history 已实现核心功能（清洗 → 嵌入 → 混合搜索 → MCP server → WebUI），需要明确它在 Claude Code 记忆系统生态中的位置：与其他开源/商业记忆方案相比，独特价值是什么？设计哲学是否需要调整？

**成功标准**：产出清晰的定位声明和差异化分析，指导后续迭代方向。

## 2. 调研发现

### 2.1 Claude Code 原生记忆能力（2026-04 现状）

Claude Code 已演化出 4 层记忆架构，全部基于本地 Markdown 文件：

| 层 | 机制 | 持久性 | 检索方式 | 关键限制 |
|---|---|---|---|---|
| CLAUDE.md | 手动/`/init` 生成的指令文件 | 永久（system prompt） | 全量加载 | 过长会降低遵循度 |
| Auto Memory | Claude 自动保存笔记到 `memory/` | 跨会话 | grep 关键词 | **200 行截断**，无语义搜索 |
| Session Memory | 后台持续提取摘要到 `summary.md` | 单次会话 | `/compact` 时加载 | 不跨会话 |
| Auto Dream (2026-03) | 会话间后台整合记忆 | 跨会话 | 重写 MEMORY.md | 8-10 min，仍受 200 行 cap |

**原生方案的核心缺失**：没有语义搜索能力，200 行 MEMORY.md cap 是硬性限制。跨会话的"找到三周前那次讨论"——原生无法实现。

### 2.2 开源 Claude Code 记忆工具

#### 第一梯队（高人气）

**claude-mem** (46K stars, v12.0, 92 contributors)
- 架构：SQLite + FTS5，Agent SDK 进行语义压缩
- 集成：Plugin（5 个 lifecycle hooks），自动捕获所有工具调用
- 特点：AI 压缩后存储，号称 10x token 节省
- 局限：**有损压缩**（LLM 决定什么重要）；FTS5 仅关键词搜索无向量；每次会话结束烧 token 做压缩；Jamie Lord 分析认为 80% 功能与原生重叠

**memsearch** (1.2K stars, Zilliz 出品, v0.3.0)
- 架构：Markdown-first，Milvus Lite 作为 shadow index
- 集成：Plugin，从 OpenClaw 提取
- 特点：Markdown 可编辑可版本控制，hybrid search (dense + BM25 + RRF)
- 局限：Milvus.db 文件锁定问题（Issue #80）；**Markdown-first 意味着需要先生成摘要——有损且需 LLM 步骤**

**memorix** (753 tests, npm package)
- 架构：Git-based + MCP，git commit 作为记忆
- 特点：跨 10+ agent 共享，Mini-Skills 自动注入
- 局限：主要面向跨 agent 协作场景

#### 第二梯队（特色方案）

| 项目 | 架构 | 特点 | 局限 |
|---|---|---|---|
| episodic-memory (233 stars) | MiniLM-L6-v2 (384d) 向量搜索 | claude-history 的前身/替代品 | 2000 字符截断、L2/cosine bug、14GB 内存、501MB 体积 |
| claude-memory-compiler (522 stars) | 纯 Markdown，LLM 提取 | 零基础设施，Karpathy 风格 | 需要 API 调用做"编译" |
| claude-hooks (mann1x) | Qdrant + KG + HyDE | 功能最全 | 需要 Qdrant server |
| mcp-memory-service (900+ stars) | ChromaDB + sentence-transformers | Web dashboard，5ms 注入 | 重基础设施 |

#### JSONL 对话索引工具（最直接竞品）

| 项目 | 架构 | 与 claude-history 的区别 |
|---|---|---|
| claude-conversation-search-mcp (ticpu) | Tantivy/BM25 | 仅关键词，无向量搜索 |
| ClaudeHistoryMCP (jhammant) | BM25 + TF-IDF | 无真正向量搜索 |
| claude-history (raine) | Field-aware scoring | 模糊搜索，非向量 |
| claude-JSONL-browser | Web viewer | 只读浏览器，无搜索引擎 |

### 2.3 商业/SaaS 记忆方案

| 产品 | 定价 | 架构 | Claude Code 集成 |
|---|---|---|---|
| Mem0 | Free-$249/mo | Vector + Graph (云端) | 官方 MCP server |
| Zep/Graphiti | Credit-based | 时序知识图谱 | Graphiti MCP (第三方) |
| GitHub Copilot Memory | 含在 $10-39/mo | 自动发现 repo 级事实 | 无（GitHub 独占） |
| Pieces LTM-2 | Free-$18.99/mo | OS 级活动捕获 | 无 |
| Augment Code | $20-200/mo | 全代码库语义索引 | 无 |
| Letta Code | Free-$20/mo | 3 层 OS 风格记忆 | MCP + plugins |

没有商业产品专门做"Claude Code 对话历史搜索"。Mem0 最接近但它是通用记忆 API；Letta Code 是完整 agent 框架。

### 2.4 通用 AI Agent 记忆框架

| 框架 | Stars | 架构 | LongMemEval | 与 claude-history 的关系 |
|---|---|---|---|---|
| Mem0 | 48K | Vector + Graph | ~49-85% | 通用记忆层，需大量适配 |
| Zep/Graphiti | 14K | 时序知识图谱 | 63.8% | 复杂部署（3+ 系统） |
| Letta | 大 | OS 风格 3 层 | — | Agent 框架，非工具 |
| MemPalace | 19.5K | 空间层次 + ChromaDB | 96.6% (争议) | 太新，benchmark 受质疑 |
| LangMem | 中 | Library + 任意存储 | — | 需 LangGraph 生态 |

这些框架解决的是"agent 记什么"，而非"搜索历史对话"——**不同问题域**。

## 3. 设计讨论过程

### 3.1 记忆哲学：提取派 vs 索引派

生态中存在两种截然不同的设计哲学：

**提取派**（claude-mem, Mem0, Letta, claude-memory-compiler）：
- LLM 决定记什么 → 提取"重要"信息 → 压缩存储
- 优势：存储小，注入 token 少
- 代价：有损、昂贵（每次存取调 API）、不确定（LLM 判断"重要性"不可靠）
- Mem0 论文自己承认 LongMemEval 只有 49-85%

**索引派**（claude-history, 部分 memsearch）：
- 全量保留原始数据 → 靠检索质量找到相关内容 → agent 自己判断
- 优势：零信息损失、零运行时 LLM 成本、确定性结果
- 代价：存储稍大（但 898MB → 28MB SQLite 已是 97% 无损压缩）

用户明确指出："最好的压缩就是不压缩，最好的检索就是向量检索，最好的记忆就是全量记忆，而且不产生 LLM 调用。"

**结论**：claude-history 坚持索引派路线。类比 Google——不让 AI 读完网页写摘要存起来，而是索引原文、靠检索质量取胜。

### 3.2 记忆的消费者：人还是 agent？

memsearch 的 Markdown-first 设计让记忆可被人类直接编辑和版本控制。claude-memory-compiler 生成人类可读的"知识文章"。Mem0 有 dashboard。

用户指出："人不需要看记忆，这是 agent 看的、查询的、维护的。"

分析：
- **写入端**：自动索引（clean --incremental + embed.py），不需要人参与
- **查询端**：agent 通过 MCP 调 search/read，人不会去翻 SQLite
- **维护端**：自动增量更新
- **人类介入场景**：仅调试（"为什么搜不到"）→ WebUI 或 CLI 足够

但 claude-history 也将全文存入 SQLite，WebUI 可以直接展示完整对话——人类可读性是**免费附赠的**，不是设计约束。这比 memsearch（Markdown 是一等公民，Milvus 是二等）更优：存储格式为 agent 优化（SQLite + 向量索引），人类可读通过 WebUI 层实现。

**结论**：存储格式为 agent 优化，人类可读性通过展示层（WebUI）而非存储层（Markdown）实现。

### 3.3 claude-history vs 竞品特征对比

| 特征 | claude-history | claude-mem | memsearch | episodic-memory | 原生 Auto Memory |
|---|---|---|---|---|---|
| 数据源 | 直接索引原始 JSONL | Hook 捕获工具调用 | 手动/auto 保存 | 索引 JSONL | Claude 自动保存 |
| 嵌入模型 | BGE-M3 (1024d) | 无 | Milvus Lite | MiniLM-L6-v2 (384d) | 无 |
| 搜索 | Hybrid (向量 + FTS5 + RRF) | FTS5 关键词 | Hybrid (dense + BM25 + RRF) | 向量 + 精确匹配 | grep |
| 信息损失 | 零（全文入库） | 有损（AI 压缩） | 有损（需生成摘要） | 有损（2000 字符截断） | — |
| LLM 运行成本 | 零 | 每会话结束调 API | 取决于配置 | 摘要生成消耗 | — |
| 存储 | SQLite + sqlite-vec | SQLite | Markdown + Milvus.db | 向量文件 | Markdown |
| GPU 加速 | ONNX GPU | 无 | 无 | 无 | — |
| 中英双语 | BGE-M3 原生支持 | — | 取决于模型 | 弱 | — |
| 部署 | MCP server (FastMCP) | Plugin (hooks) | Plugin | Plugin + MCP | 内置 |
| 代码量 | ~1000 行 Python | 大型 (v12, 92人) | 中型 | 中型 | — |

## 4. 设计方案

### 4.1 定位声明

> **claude-history 是 Claude Code 的对话搜索引擎——全量索引、向量检索、零 LLM 开销、agent-native。**
>
> 不是记忆管理器，不是笔记系统，不是知识图谱。

### 4.2 核心设计原则

**元原则：不做比做更重要。** ~1000 行代码（核心逻辑 ~200 行）达到的效果优于数万行、十几人团队的竞品。每一个"不做"的决定都在削减复杂度、消除 failure mode、减少维护负担。竞品的"高级特性"（多层记忆、遗忘曲线、冲突解决、动态注入、LLM 压缩）不是能力的体现，是架构缺陷的补丁。

1. **全量记忆，无损索引**：不做 LLM 提取/压缩。898MB JSONL → 28MB SQLite 是无损的结构化压缩，不是语义压缩。
2. **向量检索为主**：BGE-M3 1024d hybrid search（向量 + FTS5 + RRF），一次性嵌入计算，零运行时 LLM 调用。
3. **Agent-native 设计**：MCP 接口是一等公民（search / read / list_sessions），WebUI 是展示层附赠。
4. **存储为 agent 优化，可读性通过展示层实现**：SQLite + sqlite-vec 是存储格式，人类通过 WebUI 浏览——不为人类可编辑性牺牲检索效率。

### 4.3 与原生记忆的互补关系

```
Claude Code 原生记忆（CLAUDE.md + Auto Memory + Session Memory + Auto Dream）
  ↓ 解决："这个项目的规则是什么"、"上次会话的进度"
  ↓ 不解决："三周前关于 X 的讨论在哪"

claude-history（全量索引 + 向量搜索 + MCP）
  ↓ 解决："找到任何一次对话中的任何一个决策"
  ↓ 不解决：项目规则持久化（CLAUDE.md 的职责）
```

两者正交互补，不重叠。

### 4.4 架构总览

```
~/.claude/projects/**/*.jsonl
        │
        ▼
  clean.py (JSONL → SQLite，无损结构化，tool_result 按规则精简)
        │
        ▼
  embed.py (BGE-M3 FP16 嵌入，GPU/CPU 自适应)
        │
        ▼
  history.db (单文件：sessions + turns + tool_calls + vec_turns + turns_fts)
        │
        ├──→ mcp_server.py (FastMCP，agent 通过 search/read/list 查询)
        └──→ web.py + web/ (FastAPI + 前端，人类浏览)
```

### 4.5 独特优势总结

| vs 竞品 | claude-history 优势 |
|---|---|
| vs claude-mem (46K stars) | 零 LLM 运行成本；向量语义搜索 vs 仅 FTS5；全文保留 vs 有损压缩 |
| vs memsearch (Zilliz) | 直接索引原始 JSONL vs 需要 Markdown 中间层；SQLite 单文件 vs Milvus.db 锁定问题 |
| vs episodic-memory | BGE-M3 (1024d) vs MiniLM (384d)；全文入库 vs 2000 字截断；28MB vs 501MB 体积 |
| vs Mem0 (商业) | 零成本 vs $249/mo；本地部署 vs 云端依赖；确定性 vs LLM 提取不确定性 |
| vs 原生 Auto Memory | 向量语义搜索 vs grep；无 200 行 cap；覆盖全部历史对话 vs 仅 Claude 认为重要的 |

### 3.4 多层记忆、遗忘、时间加权、冲突处理是否必要？

Letta 有 core/recall/archival 三层，Mem0 有 importance-based retention，cortexgraph 有 Ebbinghaus 遗忘曲线，Zep 有 temporal validity。这些是流行框架的标配功能。

分析后结论：**这些都是提取派架构的并发症治疗方案，索引派不需要。**

| "高级特性" | 提取派为什么需要 | 索引派为什么不需要 |
|---|---|---|
| 多层记忆 | 自动注入 context，需管理"放什么进去" | agent 主动搜索，排名天然分层 |
| 遗忘/衰减 | 怕旧信息淹没 context | 搜不到 = 自然遗忘，但数据还在 |
| 冲突解决 | 提取的"事实"会矛盾 | 原始对话不矛盾，agent 看时间戳自己判断 |
| 时间加权 | 见下方独立讨论 | 不加 |

**时间加权的深入讨论：**

初始考虑在 RRF 公式加 recency boost。用户指出关键问题：**时间不是相关性的可靠代理。**

- "选 SQLite 不选 PostgreSQL 因为 X"——6 个月前，但重新评估选型时比昨天的 CSS 调试更重要
- "这个项目永远用 uv 不用 pip"——说过一次永远有效，recency 反而压低它
- "先用 mock 数据调通"——临时决定，一周后失效

Recency boost 会系统性伤害"旧但永久有效"的决策召回，同时无法识别"新但已失效"的临时决定。无法区分永久原则 vs 临时习惯 vs 项目特定规则。

用户一针见血的类比："按他们这些框架的思路，你就不应该在 Google 上搜到 *Attention is All You Need*，因为已经过了 9 年了，9 年 ML 发展日新月异，早该'遗忘'了。"——但它恰恰是搜 "attention mechanism" 时最该排第一的结果。信息价值由查询上下文决定，不由年龄决定。

**提取派的恶性循环**：时间加权不够准 → 引入 LLM 判断"什么重要" → LLM 判断本身有损（它不知道未来会搜什么）→ 再加冲突解决、多层保护、遗忘曲线来补救 → 复杂度爆炸。每个"高级特性"都在修上一个"高级特性"引入的问题。根因：**在存储阶段做了不可逆的编辑判断**。claude-history 将判断推迟到查询时——agent 在拥有完整查询上下文时自行决策，决策可逆（换个 query 就能找到不同内容），零信息损失。

**结论：搜索排名只看语义相关性 + 关键词匹配。时间戳作为元数据返回，由 agent（拥有当前对话完整上下文）自行判断时效性。不加任何时间加权。** 这与"搜索引擎不做编辑判断"的定位一致。

### 3.5 动态注入记忆到上下文是否必要？

claude-mem 在 SessionStart 自动注入相关记忆，Mem0 推荐在每次对话开头注入用户画像。是否值得借鉴？

**结论：不需要。** 理由：

1. **注入是猜测性的**：在 agent 还没问之前猜它需要什么——猜对浪费 token，猜错引入噪声
2. **CLAUDE.md 已是注入层**：永久有效的项目规则已经在 system prompt，不需要第二套注入机制
3. **对话历史应该 pull 不应该 push**：海量、按需、query-driven，不属于"每次都需要"的信息

唯一担忧：agent 不知道自己应该搜。解法不是注入，而是**教 agent 什么时候该搜**：
- MCP server 的 instructions 描述工具用途（已实现）
- CLAUDE.md 写规则："做技术决策前先搜历史对话"
- Hook 在特定事件时触发搜索建议

Push（注入）适合少量永久有效规则（CLAUDE.md 的职责）。Pull（检索）适合海量历史数据（claude-history 的职责）。两者正交，不该混合。

**落地实施**：不做动态注入，但通过两层引导机制教 agent 什么时候该主动搜索：

1. **全局 CLAUDE.md**（system prompt 级，战略指引）：在 Search Tools 段落加入 `mcp__claude-history__search` 的使用场景——技术/架构决策前、用户引用过去讨论时、决策溯源时。每个新会话的 agent 都会看到。
2. **MCP server instructions**（工具级，操作手册）：加入 "WHEN TO SEARCH"（4 个主动搜索场景）和 "SEARCH TIPS"（多 query 变体、project 过滤、search → read 工作流）。agent 发现工具时就知道具体怎么用。

两层互补：CLAUDE.md 让 agent 想到"我应该搜一下"，MCP instructions 让 agent 知道"怎么搜效果好"。

### 3.6 代码索引和知识图谱是否必要？

codebase-memory-mcp (900+ stars) 用 Tree-sitter AST 建代码知识图谱。Augment Code 做全代码库语义索引。

**结论：不需要。** Claude Code 原生已配备完整的代码理解工具链——Grep、Glob、Read、LSP——agent 直接读代码拿到的是实时、准确、零维护成本的结果。预建代码索引反而有害：代码一改索引就过时，又需要维护同步机制——又一个"补丁上的补丁"。

claude-history 索引的是**对话历史**——Claude Code 原生工具唯一覆盖不到的数据。代码有 Grep，文件有 Read，但 600+ session 的讨论内容没有任何内置工具能搜。这才是真实的、不可替代的 gap。

## 5. 开放问题

1. **分发形态**：当前是 MCP server + setup.py 一键安装。是否值得做成 Claude Code Plugin？Plugin 形态可降低安装门槛，但会受 Plugin 沙箱限制（如 GPU 访问）。
2. **跨 agent 兼容**：memorix 支持 10+ agent。MCP server 端无障碍（标准协议，任何客户端可调）。真正的适配成本在 **clean.py 数据清洗端**——每个 agent 的对话存储格式和路径都不同（Claude Code 用 `~/.claude/projects/*.jsonl`，Cursor / Codex CLI / Gemini CLI 各有自己的格式），需要为每个客户端编写独立的 parser adapter。
3. **增量嵌入优化**：当前 embed.py 对新 turn 做增量嵌入。如果 BGE-M3 升级，需要全量重建——是否需要版本化向量？
4. **多机同步**：SQLite 单文件易于复制，但 history.db 能否通过 OneDrive/Syncthing 自动同步？需测试并发写入安全性。

## 6. 信息来源

**Claude Code 原生记忆：**
- [Official Claude Code Memory Docs](https://code.claude.com/docs/en/memory)
- [Claude Code Memory System: 4 Layers, 5 Limits (Milvus Blog)](https://milvus.io/blog/claude-code-memory-memsearch.md)
- [Auto Dream Memory Consolidation Guide](https://claudelab.net/en/articles/claude-code/claude-code-auto-dream-memory-consolidation-guide)
- [Session Memory Cross-Session Context](https://claudefa.st/blog/guide/mechanics/session-memory)

**开源竞品：**
- [claude-mem](https://github.com/thedotmack/claude-mem) — 46K stars, Plugin, SQLite + FTS5 + AI compression
- [memsearch](https://github.com/zilliztech/memsearch) — 1.2K stars, Plugin, Markdown + Milvus Lite
- [episodic-memory](https://github.com/obra/episodic-memory) — 233 stars, Plugin + MCP, MiniLM vectors
- [claude-memory-compiler](https://github.com/coleam00/claude-memory-compiler) — 522 stars, Hooks, LLM extraction
- [memorix](https://github.com/AVIDS2/memorix) — MCP, cross-agent, Git-based
- [claude-hooks](https://github.com/mann1x/claude-hooks) — Hooks + MCP, Qdrant + KG
- [mcp-memory-service](https://github.com/doobidoo/mcp-memory-service) — 900+ stars, MCP, ChromaDB
- [claude-conversation-search-mcp](https://github.com/ticpu/claude-conversation-search-mcp) — MCP, Tantivy/BM25
- [ClaudeHistoryMCP](https://github.com/jhammant/ClaudeHistoryMCP) — MCP, BM25 + TF-IDF

**商业/SaaS：**
- [Mem0](https://mem0.ai/) — Free-$249/mo, Vector + Graph, $24M funding
- [Zep/Graphiti](https://www.getzep.com/) — Credit-based, Temporal KG
- [Letta/MemGPT](https://letta.com/) — Free-$20/mo, OS-tier memory hierarchy
- [GitHub Copilot Memory](https://docs.github.com/en/copilot/concepts/agents/copilot-memory) — 28-day auto-expiry
- [Pieces LTM-2](https://pieces.app/) — OS-level capture, 9-month window
- [Augment Code](https://www.augmentcode.com/) — Semantic codebase indexing

**通用记忆框架：**
- [Mem0 Paper (arXiv 2504.19413)](https://arxiv.org/abs/2504.19413) — LongMemEval ~49-85%
- [Graphiti Paper (arXiv 2501.13956)](https://arxiv.org/abs/2501.13956) — LongMemEval 63.8%
- [MemPalace](https://github.com/milla-jovovich/mempalace) — 19.5K stars, 96.6% LongMemEval (disputed)
- [LangMem](https://github.com/langchain-ai/langmem) — MIT, library approach

**批判性分析：**
- [Jamie Lord: Claude Code Memory Ecosystem is Mostly Redundant](https://lord.technology/2026/04/11/claude-codes-memory-tool-ecosystem-is-mostly-redundant-with-its-own-defaults.html) — 80% overlap with native features
- [ETH Zurich: Repository context files can reduce task success rates](https://milvus.io/blog/claude-code-memory-memsearch.md) — 60-100 line CLAUDE.md practical ceiling

**用户领域知识：**
- "最好的压缩就是不压缩，最好的检索就是向量检索，最好的记忆就是全量记忆，而且不产生 LLM 调用" — 核心设计哲学
- "人不需要看记忆，这是 agent 看的、查询的、维护的" — 确立 agent-native 设计方向
- "我们也有全文存在数据库的，也可以读出来显示在网页上" — 可读性通过展示层实现，不需要存储层可编辑
