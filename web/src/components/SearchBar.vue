<script setup lang="ts">
import { useHistoryStore } from '@/stores/history'

const store = useHistoryStore()

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter') store.doSearch()
  if (e.key === 'Escape') store.clearSearch()
}
</script>

<template>
  <div class="search-bar">
    <input
      v-model="store.searchQuery"
      type="text"
      placeholder="Search conversations..."
      @keydown="onKeydown"
      class="search-input"
    />
    <select v-model="store.searchMode" class="mode-select">
      <option value="hybrid">Hybrid</option>
      <option value="fts">Keyword</option>
      <option value="dense">Semantic</option>
    </select>
    <button @click="store.doSearch()" :disabled="store.searchLoading">
      {{ store.searchLoading ? '...' : 'Search' }}
    </button>
    <button v-if="store.isSearchMode" @click="store.clearSearch()" class="clear-btn">
      Clear
    </button>
  </div>
</template>

<style scoped>
.search-bar {
  display: flex;
  gap: 6px;
  align-items: center;
}

.search-input {
  width: 220px;
  background: var(--bg);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 4px 8px;
  font-size: 13px;
  outline: none;
}

.search-input:focus {
  border-color: var(--accent);
}

.mode-select {
  background: var(--bg);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 4px 6px;
  font-size: 12px;
  outline: none;
}

button {
  background: var(--accent);
  color: #fff;
  border: none;
  border-radius: 4px;
  padding: 5px 12px;
  font-size: 13px;
  cursor: pointer;
}

button:hover {
  background: var(--accent-dim);
}

button:disabled {
  opacity: 0.5;
  cursor: wait;
}

.clear-btn {
  background: transparent;
  border: 1px solid var(--border);
  color: var(--text-dim);
}
</style>
