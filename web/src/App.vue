<script setup lang="ts">
import { onMounted } from 'vue'
import { useHistoryStore } from '@/stores/history'
import FilterBar from '@/components/FilterBar.vue'
import SearchBar from '@/components/SearchBar.vue'
import SessionList from '@/components/SessionList.vue'
import SearchResultList from '@/components/SearchResultList.vue'
import SessionDetail from '@/components/SessionDetail.vue'

const store = useHistoryStore()
onMounted(() => store.init())
</script>

<template>
  <div class="app">
    <header class="app-header">
      <h1>Claude History</h1>
      <SearchBar />
      <FilterBar />
    </header>
    <main class="app-main">
      <aside class="sidebar">
        <SearchResultList v-if="store.isSearchMode" />
        <SessionList v-else />
      </aside>
      <section class="content">
        <SessionDetail />
      </section>
    </main>
  </div>
</template>

<style>
*,
*::before,
*::after {
  box-sizing: border-box;
  margin: 0;
  padding: 0;
}

:root {
  --bg: #1a1a2e;
  --bg-surface: #16213e;
  --bg-hover: #1f2f50;
  --bg-active: #253a5e;
  --border: #2a3a5e;
  --text: #e0e0e0;
  --text-dim: #8892a8;
  --text-user: #64b5f6;
  --text-assistant: #c8d6e5;
  --accent: #5c7cfa;
  --accent-dim: #3d5af1;
  --sidebar-w: 360px;
  --header-h: auto;
}

body {
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, monospace;
  background: var(--bg);
  color: var(--text);
  height: 100vh;
  overflow: hidden;
}

#app {
  height: 100vh;
}

.app {
  height: 100%;
  display: grid;
  grid-template-rows: auto 1fr;
}

.app-header {
  padding: 12px 16px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  background: var(--bg-surface);
}

.app-header h1 {
  font-size: 16px;
  font-weight: 600;
  white-space: nowrap;
  color: var(--accent);
}

.app-main {
  display: grid;
  grid-template-columns: var(--sidebar-w) 1fr;
  overflow: hidden;
}

.sidebar {
  border-right: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  background: var(--bg-surface);
  overflow: hidden;
}

.content {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
</style>
