<script setup lang="ts">
import { computed } from 'vue'
import { marked } from 'marked'
import type { Turn } from '@/api/client'
import ToolCallItem from './ToolCallItem.vue'

marked.setOptions({ breaks: true, gfm: true })

const props = defineProps<{ turn: Turn }>()

function formatTime(ts: string | null): string {
  if (!ts) return ''
  return ts.slice(0, 19).replace('T', ' ')
}

function renderMd(text: string): string {
  return marked.parse(text) as string
}

function getToolCall(toolName: string) {
  return props.turn.tool_calls.find((tc) => tc.tool_name === toolName)
}

const userHtml = computed(() =>
  props.turn.user_text ? renderMd(props.turn.user_text) : '',
)
</script>

<template>
  <div class="turn">
    <div class="turn-header">
      <span class="turn-index">Turn {{ turn.turn_index }}</span>
      <span class="turn-time">{{ formatTime(turn.timestamp) }}</span>
    </div>

    <div v-if="turn.user_text" class="message user">
      <div class="role">User</div>
      <div class="md-content" v-html="userHtml" />
    </div>

    <template v-for="(block, i) in turn.assistant_blocks" :key="i">
      <div v-if="block.type === 'text' && block.text" class="message assistant">
        <div class="md-content" v-html="renderMd(block.text)" />
      </div>

      <details v-else-if="block.type === 'thinking' && block.text" class="thinking-block">
        <summary>Thinking ({{ block.text.length }} chars)</summary>
        <pre class="thinking-text">{{ block.text }}</pre>
      </details>

      <div v-else-if="block.type === 'tool_use'" class="tool-inline">
        <ToolCallItem
          v-if="getToolCall(block.tool_name!)"
          :tc="getToolCall(block.tool_name!)!"
        />
        <div v-else class="tool-simple">
          <span class="tool-name">{{ block.tool_name }}</span>
          <span v-if="block.summary" class="tool-summary">{{ block.summary }}</span>
        </div>
      </div>
    </template>

    <div v-if="!turn.assistant_blocks.length && turn.tool_calls.length" class="tools-fallback">
      <ToolCallItem v-for="tc in turn.tool_calls" :key="tc.id" :tc="tc" />
    </div>
  </div>
</template>

<style scoped>
.turn {
  padding: 12px 16px;
  border-bottom: 1px solid var(--border);
}

.turn-header {
  display: flex;
  justify-content: space-between;
  margin-bottom: 8px;
}

.turn-index {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-dim);
}

.turn-time {
  font-size: 11px;
  color: var(--text-dim);
  font-family: monospace;
}

.message {
  margin-bottom: 6px;
}

.role {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  margin-bottom: 4px;
}

.user .role {
  color: var(--text-user);
}

.md-content {
  font-size: 13px;
  line-height: 1.6;
  word-break: break-word;
}

.md-content :deep(p) {
  margin: 0 0 8px 0;
}

.md-content :deep(p:last-child) {
  margin-bottom: 0;
}

.md-content :deep(code) {
  background: rgba(255, 255, 255, 0.08);
  padding: 1px 4px;
  border-radius: 3px;
  font-family: 'Consolas', 'Fira Code', monospace;
  font-size: 12px;
}

.md-content :deep(pre) {
  background: rgba(0, 0, 0, 0.3);
  padding: 8px 12px;
  border-radius: 4px;
  overflow-x: auto;
  margin: 6px 0;
}

.md-content :deep(pre code) {
  background: none;
  padding: 0;
  font-size: 12px;
  line-height: 1.4;
}

.md-content :deep(ul),
.md-content :deep(ol) {
  padding-left: 20px;
  margin: 4px 0;
}

.md-content :deep(li) {
  margin: 2px 0;
}

.md-content :deep(strong) {
  color: #fff;
}

.md-content :deep(h1),
.md-content :deep(h2),
.md-content :deep(h3),
.md-content :deep(h4) {
  margin: 12px 0 6px 0;
  color: #fff;
}

.md-content :deep(h1) { font-size: 18px; }
.md-content :deep(h2) { font-size: 16px; }
.md-content :deep(h3) { font-size: 14px; }

.md-content :deep(blockquote) {
  border-left: 3px solid var(--accent);
  padding-left: 12px;
  margin: 6px 0;
  color: var(--text-dim);
}

.md-content :deep(table) {
  border-collapse: collapse;
  margin: 6px 0;
  font-size: 12px;
}

.md-content :deep(th),
.md-content :deep(td) {
  border: 1px solid var(--border);
  padding: 4px 8px;
}

.md-content :deep(th) {
  background: rgba(255, 255, 255, 0.05);
}

.md-content :deep(a) {
  color: var(--accent);
}

.md-content :deep(hr) {
  border: none;
  border-top: 1px solid var(--border);
  margin: 8px 0;
}

.thinking-block {
  margin-bottom: 6px;
  background: rgba(92, 124, 250, 0.05);
  border-radius: 4px;
  padding: 4px 8px;
}

.thinking-block summary {
  cursor: pointer;
  font-size: 12px;
  color: var(--text-dim);
}

.thinking-text {
  font-size: 12px;
  line-height: 1.4;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--text-dim);
  max-height: 400px;
  overflow-y: auto;
  margin-top: 4px;
  font-family: inherit;
}

.tool-inline {
  margin: 4px 0;
  padding-left: 8px;
  border-left: 2px solid var(--border);
}

.tool-simple {
  display: flex;
  gap: 8px;
  align-items: baseline;
  font-size: 12px;
}

.tool-name {
  font-weight: 600;
  color: var(--accent);
}

.tool-summary {
  color: var(--text-dim);
  font-size: 11px;
}

.tools-fallback {
  margin-top: 8px;
  padding-top: 4px;
  border-top: 1px dashed var(--border);
}
</style>
