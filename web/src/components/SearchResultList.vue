<script setup lang="ts">
import { ref } from 'vue'
import { useVirtualizer } from '@tanstack/vue-virtual'
import { useHistoryStore } from '@/stores/history'

const store = useHistoryStore()
const scrollEl = ref<HTMLElement | null>(null)

const virtualizer = useVirtualizer({
  get count() {
    return store.searchResults.length
  },
  getScrollElement: () => scrollEl.value,
  estimateSize: () => 90,
  overscan: 5,
})

function formatDate(ts: string | null): string {
  if (!ts) return '?'
  return ts.slice(0, 10)
}

function openResult(sessionId: string, turnIndex: number) {
  store.openSession(sessionId, turnIndex)
}
</script>

<template>
  <div class="search-header">
    {{ store.searchResults.length }} results
    <span class="elapsed">({{ store.searchElapsed }}ms)</span>
    <span v-if="store.searchLoading" class="loading">searching...</span>
  </div>
  <div ref="scrollEl" class="search-scroll">
    <div
      v-if="!store.searchLoading && store.searchResults.length === 0"
      class="empty"
    >
      No results found.
    </div>
    <div
      v-else
      :style="{ height: virtualizer.getTotalSize() + 'px', position: 'relative' }"
    >
      <div
        v-for="item in virtualizer.getVirtualItems()"
        :key="store.searchResults[item.index].turn_id"
        class="result-item"
        :style="{
          position: 'absolute',
          top: 0,
          left: 0,
          width: '100%',
          transform: `translateY(${item.start}px)`,
        }"
        @click="openResult(store.searchResults[item.index].session_id, store.searchResults[item.index].turn_index)"
      >
        <div class="result-top">
          <span class="project-name">{{ store.searchResults[item.index].project_name }}</span>
          <span class="score">{{ store.searchResults[item.index].score.toFixed(3) }}</span>
        </div>
        <div class="result-preview">
          {{ store.searchResults[item.index].user_preview.slice(0, 120) || store.searchResults[item.index].assistant_preview.slice(0, 120) }}
        </div>
        <div class="result-meta">
          <span>{{ store.searchResults[item.index].source }}</span>
          <span class="sid">{{ store.searchResults[item.index].session_id.slice(0, 8) }}</span>
          <span class="turn-idx">turn {{ store.searchResults[item.index].turn_index }}</span>
          <span>{{ formatDate(store.searchResults[item.index].timestamp) }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.search-header {
  padding: 8px 12px;
  font-size: 12px;
  color: var(--text-dim);
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
}

.elapsed {
  opacity: 0.6;
}

.loading {
  margin-left: 8px;
  color: var(--accent);
}

.search-scroll {
  flex: 1;
  overflow-y: auto;
}

.empty {
  padding: 24px 12px;
  text-align: center;
  color: var(--text-dim);
}

.result-item {
  padding: 8px 12px;
  border-bottom: 1px solid var(--border);
  cursor: pointer;
}

.result-item:hover {
  background: var(--bg-hover);
}

.result-top {
  display: flex;
  justify-content: space-between;
  margin-bottom: 4px;
}

.project-name {
  font-weight: 600;
  font-size: 13px;
}

.score {
  font-size: 11px;
  color: var(--accent);
  font-family: monospace;
}

.result-preview {
  font-size: 12px;
  color: var(--text-dim);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.result-meta {
  font-size: 11px;
  color: var(--text-dim);
  display: flex;
  gap: 8px;
  margin-top: 3px;
  opacity: 0.7;
}

.sid {
  font-family: monospace;
}

.turn-idx {
  color: var(--accent);
  font-weight: 600;
}
</style>
