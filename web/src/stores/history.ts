import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import {
  type Session,
  type Turn,
  type SearchHit,
  getSessions,
  getSessionTurns,
  search as apiSearch,
  getProjects,
  getBranches,
} from '@/api/client'

export const useHistoryStore = defineStore('history', () => {
  // Session list
  const allSessions = ref<Session[]>([])
  const sessionsLoading = ref(false)

  // Filters
  const filterProject = ref('')
  const filterSource = ref('')
  const filterBranch = ref('')
  const filterDateFrom = ref('')
  const filterDateTo = ref('')
  const filterKeyword = ref('')

  // Metadata
  const projects = ref<string[]>([])
  const branches = ref<string[]>([])

  // Active session
  const activeSessionId = ref<string | null>(null)
  const activeSessionMeta = ref<Session | null>(null)
  const activeTurns = ref<Turn[]>([])
  const sessionLoading = ref(false)

  // Search
  const searchQuery = ref('')
  const searchMode = ref<'hybrid' | 'fts' | 'dense'>('hybrid')
  const searchResults = ref<SearchHit[]>([])
  const searchLoading = ref(false)
  const isSearchMode = ref(false)
  const searchElapsed = ref(0)

  // Target turn to scroll to (from search result click)
  const targetTurnIndex = ref<number | null>(null)

  const filteredSessions = computed(() => {
    let list = allSessions.value
    if (filterSource.value) {
      list = list.filter((s) => s.source === filterSource.value)
    }
    if (filterProject.value) {
      list = list.filter((s) => s.project_name === filterProject.value)
    }
    if (filterBranch.value) {
      list = list.filter((s) => s.git_branch === filterBranch.value)
    }
    if (filterDateFrom.value) {
      list = list.filter(
        (s) => s.start_time && s.start_time >= filterDateFrom.value,
      )
    }
    if (filterDateTo.value) {
      const to = filterDateTo.value + 'T23:59:59'
      list = list.filter((s) => s.start_time && s.start_time <= to)
    }
    if (filterKeyword.value) {
      const kw = filterKeyword.value.toLowerCase()
      list = list.filter(
        (s) =>
          s.project_name.toLowerCase().includes(kw) ||
          s.session_id.toLowerCase().includes(kw) ||
          (s.git_branch && s.git_branch.toLowerCase().includes(kw)),
      )
    }
    return list
  })

  async function init(retries = 2) {
    sessionsLoading.value = true
    try {
      const [p, b, s] = await Promise.all([
        getProjects().catch(() => [] as string[]),
        getBranches().catch(() => [] as string[]),
        getSessions({}),
      ])
      projects.value = p
      branches.value = b
      allSessions.value = s
    } catch (e) {
      if (retries > 0) {
        await new Promise((r) => setTimeout(r, 500))
        return init(retries - 1)
      }
      console.error('Failed to load sessions:', e)
    } finally {
      sessionsLoading.value = false
    }
  }

  async function openSession(sessionId: string, scrollToTurn?: number) {
    if (activeSessionId.value === sessionId) {
      if (scrollToTurn != null) targetTurnIndex.value = scrollToTurn
      return
    }
    sessionLoading.value = true
    activeSessionId.value = sessionId
    targetTurnIndex.value = scrollToTurn ?? null
    try {
      const detail = await getSessionTurns(sessionId)
      activeSessionMeta.value = detail.session
      activeTurns.value = detail.turns
    } finally {
      sessionLoading.value = false
    }
  }

  async function doSearch() {
    if (!searchQuery.value.trim()) {
      isSearchMode.value = false
      return
    }
    searchLoading.value = true
    isSearchMode.value = true
    try {
      const res = await apiSearch({
        query: searchQuery.value,
        mode: searchMode.value,
        limit: 30,
        project: filterProject.value || undefined,
        source: filterSource.value || undefined,
      })
      searchResults.value = res.hits
      searchElapsed.value = res.elapsed_ms
    } finally {
      searchLoading.value = false
    }
  }

  function clearSearch() {
    isSearchMode.value = false
    searchQuery.value = ''
    searchResults.value = []
  }

  return {
    allSessions,
    sessionsLoading,
    filterProject,
    filterSource,
    filterBranch,
    filterDateFrom,
    filterDateTo,
    filterKeyword,
    projects,
    branches,
    filteredSessions,
    activeSessionId,
    activeSessionMeta,
    activeTurns,
    sessionLoading,
    targetTurnIndex,
    searchQuery,
    searchMode,
    searchResults,
    searchLoading,
    isSearchMode,
    searchElapsed,
    init,
    openSession,
    doSearch,
    clearSearch,
  }
})
