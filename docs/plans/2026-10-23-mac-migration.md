# Windows → Mac 迁移与历史合并

日期：2026-10-23

## 目标

把 claude-history 从 Windows（`D:\onedrive\codelab\claude-history`，OneDrive 工作树，比 GitHub `corvo007/claude-history` 新：Codex 适配器等均未提交）搬到 Mac `~/claude-history`。Windows 的全部对话一次性并入数据库作为冻结的历史；Mac 作为活跃端，沿用"MCP 启动时后台增量索引"的机制。

## 数据来源与完整性核对

| 来源 | 位置 | 处理 |
|------|------|------|
| Windows `history.db` | OneDrive 工作树 | 直接复用（1.8 GB，1,173 Claude + 553 Codex 会话，全部带 summary，21.4 万块全部已嵌入） |
| Windows Claude 原始转录 | `/Volumes/Game/onedrive/claude-config/user/transcripts/<project>/*.jsonl`（`sync-user-config.ps1` 的 robocopy 副本；`C:\Users\oscar\.claude\projects` 本身已被清理） | 与 DB 按 session_id 比对：664 个文件不在 DB → 导入后新增 21 个会话 / 236 轮（其余是空会话或续接会话，内部 sessionId 已在库内）；703 个"文件末尾时间晚于 end_time"抽样全为误报（末尾是 system/summary 记录） |
| Windows Codex rollouts | `/Volumes/Win11/Users/oscar/.codex/sessions`（573 个） | 27 个不在 DB → 新增 16 会话 / 68 轮；state 库从 NTFS 只读挂载复制一份再传 `--codex-state-db` |
| Mac Claude / Codex | `~/.claude/projects`、`~/.codex/sessions` | `clean.py --incremental` 默认路径：98 会话 / 1,051 轮 |

补导入时用临时目录放符号链接（保持原目录结构）作为 `--source` / `--codex-source`，完成后 `UPDATE sessions SET source_path = replace(...)` 改回真实路径，并删除临时路径的 `sync_state` 行。

**为什么不整体重跑 Windows 转录**：`write_session` 的 upsert 会用 `excluded.summary` 覆盖 summary，而 Windows 会话的 summary 来自 Windows 的 `~/.claude/usage-data/session-meta`，Mac 上没有；整体重跑会把 1,726 个会话的摘要清空。

合并后：Claude 1,219 会话 + Codex 632 会话，25,350 轮，时间跨度 2026-01-03 → 2026-10-23。

## 嵌入模型

Mac 无 CUDA，原代码会落到 CPU jina-v2-base-zh（768d）并丢弃 Windows 的 BGE-M3 1024d 向量重算。实测 M5 CPU 约 4 块/s，21.8 万块需 ~16 h，不可接受。实验记录、结论和最终方案见下文。

## 配置

- Claude Code：`claude mcp add --scope user claude-history --env CLAUDE_HISTORY_DB=~/claude-history/history.db -- ~/claude-history/.venv/bin/python ~/claude-history/mcp_server.py`
- Codex：`~/.codex/config.toml` 增加 `[mcp_servers.claude-history]`（与 Windows 相同，`startup_timeout_sec = 120`）
- 依赖：Homebrew `uv` + `uv sync`（Python 3.12.15 由 uv 下载）

## 实验记录（嵌入后端）

| 方案 | 吞吐 | 与存量向量余弦 | 备注 |
|------|------|----------------|------|
| fastembed jina-v2-base-zh CPU | 3.8 块/s（threads=10 反而 1.2） | 不可比（768d） | 全量重算 ~16 h |
| torch MPS BGE-M3 fp16，CLS 池化 | 11.6–13.2 块/s | mean 0.67 | 池化方式与 GpuEmbedder 不同 |
| torch MPS BGE-M3 fp16，掩码均值池化 | 12.2 块/s | mean 0.957 / min 0.654 / p10 0.89 | 与 hotchpotch ONNX 输出不完全一致，不能与存量向量混用 |
| hotchpotch fp16 ONNX + ORT 1.24 CPU EP | — | — | 初始化失败：图优化器 `SimplifiedLayerNormFusion` 找不到插入的 Cast 节点；1.31 修复 |
| hotchpotch fp16 ONNX + ORT 1.31 CPU EP（**正确输入**：前缀 + 正文） | 0.69 块/s | mean 0.979 / min 0.960 | 与 torch MPS 逐条一致（0.9997–1.0003） |
| torch MPS BGE-M3 fp16 均值池化（正确输入） | 11–18 块/s（小样本）；37 块/s（3,000 文档、按长度排序、batch 64） | mean 0.985 / min 0.918 | 短文本偏差最大 |
| hotchpotch fp16 ONNX + ORT 1.31 CoreML EP（MLProgram，固定 8×512） | 8 分钟仍在编译 | — | 缓存里 54 个子模型 / 2.1 GB → 图被切成 50+ 分区，放弃 |

**前几轮对比全部是方法错误，Windows 向量没有问题。**

1. 第一轮 0.957：用了裸正文，而嵌入输入是 `render_document_text()` 生成的 `[source/project] [date] [field]\n` + 正文。
2. 第二轮 0.98（短文本偏差最大，当时误判为"CUDA fp16 批内 padding 泄漏"）：前缀里的项目名由 `Path(project).name` 得到，Windows 路径 `D:\onedrive\codelab\paper-qa-ui` 在 macOS 的 POSIX `Path` 下反斜杠不是分隔符，项目名变成整条路径。前缀长了约 9 个 token，短文本里前缀占比最大，所以偏得最远——和 padding 泄漏的表征一模一样。
3. 用 `PureWindowsPath` 取项目名后：MPS 向量 vs Windows 存量向量，64 条样本 **min 0.9996 / mean 1.0000**。同一 ONNX 文件在 Mac CPU EP、torch MPS、torch fp32 CPU 三条路线互相一致（0.9997+），现在也与 Windows 一致。

同一个 bug 还会让 Mac 上的 tokenizer 精化预算少 9 个 token，把贴着 512 上限的块再切出一个约 9 token 的尾巴：第一次全量重算启动时就多出 106,044 个块（91% ≤ 16 token），这也是发现问题的入口。hotchpotch 与 BAAI 两份 tokenizer.json 在 1,500 个块上计数完全相同，不是 tokenizer 的问题。

**修复**：新增 `project_names.py::project_name()`（Windows 路径走 `PureWindowsPath`，其余走 `PurePosixPath`），`embed.py` 的前缀、`search.py` / `mcp_server.py` / `web.py` 的项目名显示统一改用它。这是一个跨平台前提漂移（第一原则 #20）：`Path(project).name` 隐含"项目路径和运行机器同平台"，库跨平台迁移后前提失效。

### 保留旧向量的影响（在前缀 bug 未修时测的，已失效）

当时测得"查询用新向量、文档全是旧向量"前十重叠 7.5/10、第一名一致 57%——这是前缀 bug 制造的差异，不是 Windows 向量的缺陷。前缀修复后新旧向量同一空间，不存在混用问题。

## 最终方案（2026-10-23 13:50）

- **保留 Windows 全部 213,786 个向量**，只嵌入新增块：实际 10,934 块（Mac 新会话 + 重导入会话的重投影 + 415 个精化块），MPS 约 10 分钟（后半段与一个 MCP 自动索引并发，速率从 38 降到 18 块/s）。第一次启动的全量重算（13:16，预计 2.4 h）在 6% 时停止，库从 OneDrive 原件重新恢复并重做三次导入。
- 最终状态（13:50）：`search_documents` 224,109 = `vec_documents` 224,109，1024d，`dense_index_complete=1`，`tokenizer_refined_through=378542`。混合检索冒烟测试通过（Windows 时期 Elasticsearch 讨论、Mac 时期 CoreML 讨论均命中，项目名显示正确）。
- **并发事故**：手动 `embed.py` 不持 `indexing.lock`，占位锁一移除，一个新启动的 MCP 服务（Claude Code 后台 spare 进程）立刻跑了 `trigger=auto` 增量索引，与手动运行同时写 `vec_documents`，产生 1,792 个重复行（同一 `document_id` 两条），事后按 rowid 去重。教训：手动跑 `clean.py` / `embed.py` 之前先确认没有 MCP 服务在跑索引，或者让手动路径也走同一把锁（待做）。
- **旧进程必须重启**：代码改动前启动的 MCP 服务（Codex 应用 3 个、Claude Code 1 个）内存里仍是旧 `embed.py`（无 MPS 嵌入器、前缀 bug 未修），语义检索会用 768d 的 jina 查询打 1024d 索引。已 kill，由客户端下次会话重新拉起。
- `embed.py` 收尾打印原来用 `vec_count`（向量总数）冒充"本次嵌入数"，已改为同时打印两者。
- `embed.py` 新增 `MpsEmbedder(GpuEmbedder)`：同一 BGE-M3 tokenizer（`BAAI/bge-m3/tokenizer.json`，与 hotchpotch 版计数一致）、同样的截断与掩码均值池化，模型为 torch fp16 的 `BAAI/bge-m3` 跑在 MPS；继承 GpuEmbedder 的 `refinement_key`，Windows 的分块状态直接沿用；`embed_batch` 内部按长度排序、64 条一个子批。`create_embedder` 顺序：CUDA → MPS → CPU；`update_index` 的目标维度判断同步。先 `local_files_only=True` 加载，缓存缺失才联网。
- `pyproject.toml` 增加可选依赖组 `mps = [torch, transformers]`；`bootstrap.py` / `setup.py` 在 darwin-arm64 自动 `--extra mps`。ORT 升级到 1.31.0（1.24 的图优化器在 fp16 BGE-M3 图上初始化即崩）。
- 清理：CoreML 缓存 2.1 GB、hotchpotch ONNX 1.1 GB、jina fastembed 缓存 0.6 GB 已删。
- 教训（验证纪律）：对照实验的输入必须逐字节等于生产输入——先 `assert` 文本相同再比向量；"偏差与长度负相关"同时符合 padding 泄漏和前缀污染两种解释，归因前要找能区分二者的实验（这里是：直接对比 Windows 与 Mac 渲染出的前缀字符串）。
