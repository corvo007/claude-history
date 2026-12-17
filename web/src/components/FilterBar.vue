<script setup lang="ts">
import { useHistoryStore } from '@/stores/history'

const store = useHistoryStore()
</script>

<template>
  <div class="filter-bar">
    <select v-model="store.filterSource" aria-label="Conversation source">
      <option value="">All agents</option>
      <option value="claude">Claude Code</option>
      <option value="codex">Codex</option>
      <option value="antigravity">Antigravity</option>
      <option value="opencode">OpenCode</option>
      <option value="gemini">Gemini CLI</option>
      <option value="cursor">Cursor</option>
      <option value="copilot">GitHub Copilot</option>
      <option value="cline">Cline</option>
      <option value="roo">Roo Code</option>
      <option value="kilo">Kilo Code</option>
    </select>
    <select v-model="store.filterProject">
      <option value="">All projects</option>
      <option v-for="p in store.projects" :key="p" :value="p">{{ p }}</option>
    </select>

    <select v-model="store.filterBranch">
      <option value="">All branches</option>
      <option v-for="b in store.branches" :key="b" :value="b">{{ b }}</option>
    </select>

    <input
      type="date"
      v-model="store.filterDateFrom"
      placeholder="From"
      title="Date from"
    />
    <input
      type="date"
      v-model="store.filterDateTo"
      placeholder="To"
      title="Date to"
    />
  </div>
</template>

<style scoped>
.filter-bar {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}

select,
input {
  background: var(--bg);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 4px 8px;
  font-size: 13px;
  outline: none;
}

select:focus,
input:focus {
  border-color: var(--accent);
}

input[type='date'] {
  width: 130px;
}

.keyword-input {
  width: 140px;
}
</style>
