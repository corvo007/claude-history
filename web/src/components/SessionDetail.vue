<script setup lang="ts">
import { ref, watch, nextTick, computed, onMounted, onUnmounted } from 'vue'
import { useVirtualizer } from '@tanstack/vue-virtual'
import { useHistoryStore } from '@/stores/history'
import TurnItem from './TurnItem.vue'

const store = useHistoryStore()
const scrollEl = ref<HTMLElement | null>(null)

const PAGE_SIZE = 20

const navPageStart = ref(0)
const currentVisibleIndex = ref(0)

const virtualizer = useVirtualizer({
  get count() {
    return store.activeTurns.length
  },
  getScrollElement: () => scrollEl.value,
  estimateSize: () => 200,
  overscan: 3,
})

function updateVisibleIndex() {
  const el = scrollEl.value
  if (!el) return
  const scrollTop = el.scrollTop + 2
  const items = virtualizer.value.getVirtualItems()
  let best = 0
  for (const item of items) {
    if (item.start <= scrollTop) {
      best = item.index
    }
  }
  currentVisibleIndex.value = best
}

let scrollRaf = 0
function onScroll() {
  cancelAnimationFrame(scrollRaf)
  scrollRaf = requestAnimationFrame(updateVisibleIndex)
}

watch(scrollEl, (el, oldEl) => {
  oldEl?.removeEventListener('scroll', onScroll)
  el?.addEventListener('scroll', onScroll, { passive: true })
})

onUnmounted(() => {
  scrollEl.value?.removeEventListener('scroll', onScroll)
  cancelAnimationFrame(scrollRaf)
})

watch(
  () => store.activeSessionId,
  () => {
    navPageStart.value = 0
    currentVisibleIndex.value = 0
  },
)

function scrollToTurn(turnIdx: number) {
  const el = scrollEl.value
  if (!el) return

  // Poke the scroll to activate virtualizer's internal scroll handler
  // (scrollToIndex silently fails until the scroll element has been scrolled at least once)
  if (el.scrollTop === 0) {
    el.scrollTop = 1
    el.scrollTop = 0
  }

  // Rough jump to render items near target, then precise correction
  el.scrollTop = turnIdx * 200
  requestAnimationFrame(() => {
    virtualizer.value.scrollToIndex(turnIdx, { align: 'start' })
    setTimeout(() => {
      virtualizer.value.scrollToIndex(turnIdx, { align: 'start' })
    }, 50)
  })

  navPageStart.value = Math.floor(turnIdx / PAGE_SIZE) * PAGE_SIZE
  currentVisibleIndex.value = turnIdx
}

watch(
  () => store.targetTurnIndex,
  async (idx) => {
    if (idx == null) return
    const turnIdx = store.activeTurns.findIndex((t) => t.turn_index === idx)
    store.targetTurnIndex = null
    if (turnIdx < 0) return
    await nextTick()
    await nextTick()
    // Extra frame for virtualizer to bind to the scroll element after remount
    await new Promise((r) => requestAnimationFrame(r))
    scrollToTurn(turnIdx)
  },
)

const navDots = computed(() => {
  const total = store.activeTurns.length
  const start = navPageStart.value
  const end = Math.min(start + PAGE_SIZE, total)
  return Array.from({ length: end - start }, (_, i) => start + i)
})

function onDotClick(index: number) {
  const total = store.activeTurns.length
  const isLastDot = index === navPageStart.value + PAGE_SIZE - 1
  const isFirstDot = index === navPageStart.value

  scrollToTurn(index)

  if (isLastDot && index < total - 1) {
    navPageStart.value = index
  } else if (isFirstDot && navPageStart.value > 0) {
    navPageStart.value = Math.max(0, index - PAGE_SIZE + 1)
  }
}

function formatDate(ts: string | null): string {
  if (!ts) return '?'
  return ts.slice(0, 19).replace('T', ' ')
}

function turnPreview(index: number): string {
  const turn = store.activeTurns[index]
  if (!turn) return ''
  const text = turn.user_text || ''
  return `Turn ${turn.turn_index}: ${text.slice(0, 60)}`
}
</script>

<template>
  <div v-if="!store.activeSessionId" class="empty-state">
    Select a session to view conversation
  </div>
  <div v-else-if="store.sessionLoading" class="empty-state">Loading...</div>
  <template v-else-if="store.activeSessionMeta">
    <div class="detail-header">
      <div class="detail-title">
        <strong>{{ store.activeSessionMeta.project_name }}</strong>
        <span class="detail-sid">{{ store.activeSessionMeta.session_id.slice(0, 12) }}</span>
      </div>
      <div class="detail-meta">
        <span>{{ formatDate(store.activeSessionMeta.start_time) }} &rarr; {{ formatDate(store.activeSessionMeta.end_time) }}</span>
        <span>{{ store.activeTurns.length }} turns</span>
        <span v-if="store.activeSessionMeta.git_branch" class="branch">
          {{ store.activeSessionMeta.git_branch }}
        </span>
      </div>
    </div>
    <div class="detail-body">
      <div ref="scrollEl" class="turns-scroll" :key="store.activeSessionId">
        <div :style="{ height: virtualizer.getTotalSize() + 'px', position: 'relative' }">
          <div
            v-for="item in virtualizer.getVirtualItems()"
            :key="store.activeTurns[item.index].id"
            :ref="(el) => { if (el) virtualizer.measureElement(el as HTMLElement) }"
            :data-index="item.index"
            :style="{
              position: 'absolute',
              top: 0,
              left: 0,
              width: '100%',
              transform: `translateY(${item.start}px)`,
            }"
          >
            <TurnItem :turn="store.activeTurns[item.index]" />
          </div>
        </div>
      </div>

      <div v-if="store.activeTurns.length > 1" class="turn-nav">
        <div class="nav-range">
          {{ navPageStart + 1 }}-{{ Math.min(navPageStart + PAGE_SIZE, store.activeTurns.length) }}
        </div>
        <div class="nav-dots">
          <div
            v-for="idx in navDots"
            :key="idx"
            class="nav-dot"
            :class="{ active: idx === currentVisibleIndex }"
            :title="turnPreview(idx)"
            @click="onDotClick(idx)"
          />
        </div>
        <div class="nav-range">
          /{{ store.activeTurns.length }}
        </div>
      </div>
    </div>
  </template>
</template>

<style scoped>
.empty-state {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100%;
  color: var(--text-dim);
  font-size: 14px;
}

.detail-header {
  padding: 10px 16px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-surface);
  flex-shrink: 0;
}

.detail-title {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 14px;
}

.detail-sid {
  font-size: 12px;
  font-family: monospace;
  color: var(--text-dim);
}

.detail-meta {
  display: flex;
  gap: 12px;
  font-size: 12px;
  color: var(--text-dim);
  margin-top: 4px;
}

.branch {
  background: var(--bg);
  padding: 0 4px;
  border-radius: 3px;
}

.detail-body {
  flex: 1;
  display: flex;
  overflow: hidden;
}

.turns-scroll {
  flex: 1;
  overflow-y: auto;
  scrollbar-width: none;
}

.turns-scroll::-webkit-scrollbar {
  display: none;
}

.turn-nav {
  width: 28px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  background: var(--bg-surface);
  border-left: 1px solid var(--border);
}

.nav-range {
  font-size: 8px;
  color: var(--text-dim);
  padding: 4px 0;
  text-align: center;
  flex-shrink: 0;
  opacity: 0.6;
}

.nav-dots {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: space-evenly;
  padding: 12px 0;
}

.nav-dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: var(--border);
  cursor: pointer;
  transition: all 0.15s;
  flex-shrink: 0;
}

.nav-dot:hover {
  background: var(--accent);
  transform: scale(1.4);
}

.nav-dot.active {
  background: var(--accent);
  box-shadow: 0 0 6px var(--accent);
}
</style>
