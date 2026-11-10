# 共享嵌入服务：每台机器只放一份 BGE-M3

日期：2026-11-10　状态：已实现，已验证（见下）

## 为什么

2026-11-10 21:40，Mac（M5，16 GB）内核 panic：`watchdog timeout: no checkins from watchdogd in 93 seconds`。
panic 日志里内存压缩器到了段上限（"100% of segments limit (BAD)"），空闲页约 14 MB。

占用最大的是 12 个 `mcp_server.py`，每个约 3.15 GB，合计约 37 GB。每个 Claude Code / Codex 会话
各起一个 MCP server，而每个 server 都会自己加载 BGE-M3，然后一直留到会话关闭：

- 启动时后台索引走 `update_index(embedder_factory=_get_embedder)`；
- 第一次语义检索也走 `_get_embedder()`；
- 加载后模型放在全局变量里，不释放。

实测一个已加载模型的进程 `phys_footprint` 为 3.2 GB，其中 2.1 GB 是 MPS 显存（IOAccelerator）；
没加载模型的进程只有 73–91 MB。当晚另一个会话又在跑重任务，几样叠在一起就超过了内存。

## 怎么改

- 新增 `embed_service.py`：一个进程持有模型，监听 `127.0.0.1` 的随机端口。端口和随机 token 写在
  `embedder.json`（权限 600），每个请求都要带 token。
  - 支持两种操作：`embed`（文本 → 向量）和 `index`（在服务进程里跑 `embed.update_index`）。
  - 所有模型调用经一把锁串行执行：MPS 不能多线程同时用。
- 第一个需要模型的客户端负责启动服务：用 `embedder.spawn.lock`（O_EXCL）保证只启动一次，
  其余客户端等 `embedder.json` 出现。
  - 服务连续 `CLAUDE_HISTORY_EMBEDDER_IDLE` 秒（默认 600）没有请求就退出。退出前先删掉 `embedder.json`，
    这样新来的客户端会重新启动服务，不会去连一个正在关闭的进程。
- `mcp_server.py`：
  - 删掉进程内的 `_get_embedder`；
  - 检索用 `embed_texts([query])` 取向量。取不到时退回关键词检索，并在结果开头注明原因；
  - 启动索引改为先在子进程跑 `clean.py`（与原来相同），再调 `embed_service.index(...)`。
- `web.py`、`search.py` 的 CLI 也改走服务，不再各自加载模型。
- `_pid_is_running` 移到 `process_utils.py`，供 MCP 的索引锁和服务的启动锁共用。

## 验证（2026-11-10）

- 53 个单元测试通过。
- 3 个客户端同时请求，只起了 1 个服务。冷启动 6.3 s，其中模型加载 5.3 s；热请求 0.06 s。
  返回的向量为 1024 维、单位长度。
- 服务进程 `phys_footprint` 2.2 GB（峰值 2.6 GB）。
- 一次 hybrid 检索之后，MCP 进程 79 MB，没有 import torch。
- 经服务跑的 `index` 正常完成，`indexing.log` 记为服务的 pid。
- 模拟服务起不来：结果开头出现 "Semantic search unavailable…"，照常返回关键词结果。
- 空闲退出：空闲阈值设为 30 s 测试。最后一次请求后约 30 s 服务退出，`embedder.json` 已删除，
  没有残留的服务进程。

## 生效方式

已经在运行的 MCP server 仍是旧代码。各会话重启，或在会话里重连 claude-history MCP 后才会改用服务。
