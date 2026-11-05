<script setup lang="ts">
import { ref } from 'vue'
import { useVirtualizer } from '@tanstack/vue-virtual'
import { useHistoryStore } from '@/stores/history'

const store = useHistoryStore()
const scrollEl = ref<HTMLElement | null>(null)

const virtualizer = useVirtualizer({
  get count() {
    return store.filteredSessions.length
  },
  getScrollElement: () => scrollEl.value,
  estimateSize: () => 72,
  overscan: 5,
})

function formatTime(ts: string | null): string {
  if (!ts) return '?'
  return ts.slice(0, 19).replace('T', ' ')
}
</script>

<template>
  <div class="session-list-header">
    {{ store.filteredSessions.length }} sessions
    <span v-if="store.sessionsLoading" class="loading">loading...</span>
  </div>
  <div ref="scrollEl" class="session-list-scroll">
    <div :style="{ height: virtualizer.getTotalSize() + 'px', position: 'relative' }">
      <div
        v-for="item in virtualizer.getVirtualItems()"
        :key="store.filteredSessions[item.index].session_id"
        class="session-item"
        :class="{ active: store.activeSessionId === store.filteredSessions[item.index].session_id }"
        :style="{
          position: 'absolute',
          top: 0,
          left: 0,
          width: '100%',
          height: item.size + 'px',
          transform: `translateY(${item.start}px)`,
        }"
        @click="store.openSession(store.filteredSessions[item.index].session_id)"
      >
        <div class="session-preview">
          {{ store.filteredSessions[item.index].preview || '(no summary)' }}
        </div>
        <div class="session-meta">
          <span>{{ store.filteredSessions[item.index].source }}</span>
          <span class="project-name">{{ store.filteredSessions[item.index].project_name }}</span>
          <span class="turns">{{ store.filteredSessions[item.index].turn_count }} turn(s)</span>
          <span v-if="store.filteredSessions[item.index].git_branch" class="branch">
            {{ store.filteredSessions[item.index].git_branch }}
          </span>
          <span class="time">{{ formatTime(store.filteredSessions[item.index].end_time || store.filteredSessions[item.index].start_time) }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.session-list-header {
  padding: 8px 12px;
  font-size: 12px;
  color: var(--text-dim);
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
}

.loading {
  margin-left: 8px;
  color: var(--accent);
}

.session-list-scroll {
  flex: 1;
  overflow-y: auto;
}

.session-item {
  padding: 8px 12px;
  border-bottom: 1px solid var(--border);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 4px;
}

.session-item:hover {
  background: var(--bg-hover);
}

.session-item.active {
  background: var(--bg-active);
  border-left: 3px solid var(--accent);
}

.session-preview {
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  line-height: 1.4;
}

.session-meta {
  display: flex;
  gap: 8px;
  font-size: 11px;
  color: var(--text-dim);
  align-items: center;
}

.project-name {
  font-weight: 600;
  color: var(--accent);
  flex-shrink: 0;
}

.turns {
  flex-shrink: 0;
}

.branch {
  background: var(--bg);
  padding: 0 4px;
  border-radius: 3px;
  max-width: 100px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.time {
  flex-shrink: 0;
  margin-left: auto;
  font-family: monospace;
  font-size: 10px;
}
</style>
