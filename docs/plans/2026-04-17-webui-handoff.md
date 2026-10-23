---
name: webui-handoff-2026-04-17
description: WebUI implementation handoff — what was built, what's broken (scrollToIndex bug), all debugging findings for next session
type: project
originSessionId: 251146f0-01ea-4fbd-8651-029ca1203367
---
## WebUI Implementation Handoff (2026-04-17)

### What was built

**Backend** (`web.py`): FastAPI server serving both REST API and Vue SPA.
- 6 endpoints: `/api/sessions`, `/api/sessions/{id}/turns`, `/api/projects`, `/api/branches`, `/api/search`, `/api/stats`
- Hybrid search (FTS5 + sqlite-vec vectors + RRF fusion), reuses `search.py` functions
- Lazy embedder singleton with thread-safe init
- Production: serves `web_dist/` as static files

**Frontend** (`web/`): Vue 3 + TypeScript + Vite + Pinia + TanStack Vue Virtual + marked.
- Two-pane layout: session list (left) + conversation detail (right)
- Virtual scrolling for both session list and turn list
- Markdown rendering for user/assistant text
- Interleaved assistant blocks (text → tool → text → tool) preserving original order
- Filters: project dropdown, branch dropdown, date range
- Search: hybrid/keyword/semantic mode toggle
- Turn navigation dots (20 per page, paginated)
- Search results show session_id, turn index, click to jump

### Clean.py improvements made in this session

1. **System tag stripping**: `<task-notification>`, `<command-name>`, `<local-command-caveat>`, `<bash-input>`, etc. stripped from user_text via regex
2. **Summary prompt filtering**: "Context: This summary will be shown" user messages skipped
3. **Summary-only turn filtering**: turns with only `<summary>` in assistant_text dropped
4. **No-user-text session filtering**: sessions where all user messages were system-injected → dropped
5. **No-assistant session filtering**: sessions where assistant never responded (auth errors) → dropped
6. **Empty session cleanup**: 0-turn sessions deleted from DB with proper FK cascade (tool_calls → vec_turns → turns → sessions)
7. **`<summary>` extraction**: stored in `sessions.summary` column for preview display
8. **Session-meta backfill**: `~/.claude/usage-data/session-meta/{sid}.json` → `first_prompt` used as fallback summary, filtering out literal "No prompt"
9. **Final fallback**: sessions still without summary get first user_text
10. **`assistant_blocks` column**: JSON array preserving interleaved text/thinking/tool_use order per turn
11. **Line buffering**: both clean.py and embed.py add `sys.stdout.reconfigure(line_buffering=True)` for real-time progress
12. **Default verbose**: `--quiet` flag instead of `--verbose`
13. **Backup source support**: `--source D:/onedrive/claude-config/user/transcripts` imports old sessions

### Embed.py improvements

1. **Orphan vector cleanup**: deletes vec_turns where turn_id not in turns
2. **FTS stale detection**: samples a rowid to check if it exists in turns, triggers rebuild if not (count-only check was insufficient)
3. **Line buffering**: same as clean.py

### Data stats
- 674 raw JSONL files → 954 sessions after backup import → filtered to ~180 real sessions (current run) or ~954 with backup
- Turn IDs range: 54110-70377 (auto-increment, gaps from re-processing)
- FTS/vector indexes fully rebuilt

---

## OPEN BUG: scrollToIndex jumps to wrong position

### Symptom
When clicking a search result to jump to a specific turn, the scroll jumps to a **random-seeming position** instead of the target turn. Observed pattern: jumps to turn 22, 17, 40 regardless of target. On second click (same session, same target), it works correctly.

### Root cause (partially identified)
TanStack Vue Virtual v3's `virtualizer.value.scrollToIndex(N, { align: 'start' })` **silently does nothing** on first invocation after:
1. Session switch (scroll container remounts via `:key`)
2. Same-session jump (virtualizer already has data)

**Key finding**: after the user manually scrolls even 1px, `scrollToIndex` starts working. This suggests the virtualizer's internal scroll binding or measurement cache needs to be "activated" by a real scroll event.

### What was tried (all failed or partially failed)
1. `await nextTick()` then `scrollToIndex` → no scroll
2. Double `nextTick` + `requestAnimationFrame` → no scroll
3. `setTimeout(scrollToIndex, 0)` → no scroll
4. Retry loop (check `getVirtualItems()` visibility, retry 5x at 50ms) → scrollToIndex still no-ops
5. `getOffsetForIndex(idx, 'start')` + manual `el.scrollTop` → returns wrong offset values
6. Three-step: `el.scrollTop = idx * 200` (rough) → rAF `scrollToIndex` → 50ms retry → **partially works** but lands on wrong turn
7. "Poke" scroll: `el.scrollTop = 1; el.scrollTop = 0;` before scrollToIndex → **still unreliable**

### Current implementation (in SessionDetail.vue)
```javascript
function scrollToTurn(turnIdx) {
  const el = scrollEl.value
  if (!el) return
  // Poke to activate
  if (el.scrollTop === 0) { el.scrollTop = 1; el.scrollTop = 0; }
  // Rough jump
  el.scrollTop = turnIdx * 200
  // Precise correction
  requestAnimationFrame(() => {
    virtualizer.value.scrollToIndex(turnIdx, { align: 'start' })
    setTimeout(() => {
      virtualizer.value.scrollToIndex(turnIdx, { align: 'start' })
    }, 50)
  })
}
```

### Debugging data
- `el.scrollTop = N` (raw DOM) works perfectly — scroll container is functional
- `virtualizer.value.scrollToIndex()` called successfully (no error thrown) but scroll doesn't move
- After session load: turns array has correct data, `findIndex` returns correct array index
- The "random" positions (turn 22, 17, 40) may correspond to `estimateSize() * N / actualAverageSize` — the rough jump `el.scrollTop = turnIdx * 200` overshoots or undershoots because actual turn heights vary wildly (some turns are 50px, some are 2000px+)

### Suggested next steps
1. **Try `initialOffset`** option on virtualizer: set it when creating the virtualizer to jump to position on mount
2. **Try replacing `scrollToIndex` with direct offset calculation**: iterate virtualizer's measurement cache to compute exact offset
3. **Try `scrollToOffset`** instead of `scrollToIndex` — might bypass the broken code path
4. **Check TanStack Virtual source**: look at what `scrollToIndex` does internally, specifically the `scrollToFn` and whether it requires the scroll element to have fired a scroll event first
5. **Consider abandoning virtual list for turns**: if turns per session rarely exceed 200, the performance benefit is minimal and regular DOM scrolling with `element.scrollIntoView()` would be trivially reliable

### Related issues
- https://github.com/TanStack/virtual/issues/615 — "Scrolling to index is incorrectly aligned for first effect in dynamic mode"
- https://github.com/TanStack/virtual/issues/216 — "scrollToIndex and dynamic size"

---

## Other notes

- Claude Code's summary system has **57% misunderstanding rate**: 475 summary sessions, only 204 generated proper `<summary>`, 271 Claude misunderstood the prompt and started executing instead
- Session-meta files at `~/.claude/usage-data/session-meta/` contain useful metadata (first_prompt, duration, token counts) — currently only `first_prompt` is used
- Backup transcripts at `D:/onedrive/claude-config/user/transcripts/` cover 2026-01-23 to 2026-04-16
- `web_dist/` is the build output (gitignored), served by FastAPI in production
- FTS5 content table (`content='turns'`) requires explicit `rebuild` after turn IDs change — count comparison alone is insufficient, must sample a rowid to verify it exists in turns
