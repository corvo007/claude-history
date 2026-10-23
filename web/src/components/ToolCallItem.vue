<script setup lang="ts">
import type { ToolCall } from '@/api/client'

defineProps<{ tc: ToolCall }>()
</script>

<template>
  <div class="tool-call" :class="{ error: tc.is_error }">
    <div class="tool-header">
      <span class="tool-name">{{ tc.tool_name }}</span>
      <span v-if="tc.summary" class="tool-summary">{{ tc.summary }}</span>
    </div>
    <details v-if="tc.agent_prompt || tc.agent_result" class="tool-details">
      <summary>Agent details</summary>
      <div v-if="tc.agent_prompt" class="agent-block">
        <div class="agent-label">Prompt</div>
        <pre class="agent-text">{{ tc.agent_prompt }}</pre>
      </div>
      <div v-if="tc.agent_result" class="agent-block">
        <div class="agent-label">Result</div>
        <pre class="agent-text">{{ tc.agent_result }}</pre>
      </div>
    </details>
  </div>
</template>

<style scoped>
.tool-call {
  font-size: 12px;
  padding: 2px 0;
}

.tool-call.error .tool-name {
  color: #f44;
}

.tool-header {
  display: flex;
  gap: 8px;
  align-items: baseline;
}

.tool-name {
  font-weight: 600;
  color: var(--accent);
  font-size: 12px;
  flex-shrink: 0;
}

.tool-summary {
  color: var(--text-dim);
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tool-details {
  margin-top: 4px;
  margin-left: 12px;
}

.tool-details summary {
  cursor: pointer;
  color: var(--text-dim);
  font-size: 11px;
}

.agent-block {
  margin-top: 4px;
}

.agent-label {
  font-size: 11px;
  color: var(--text-dim);
  font-weight: 600;
}

.agent-text {
  font-size: 12px;
  color: var(--text);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 200px;
  overflow-y: auto;
  background: var(--bg);
  padding: 4px 8px;
  border-radius: 4px;
  margin-top: 2px;
}
</style>
