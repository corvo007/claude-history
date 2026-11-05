export interface Session {
  session_id: string
  source: string
  project: string | null
  project_name: string
  start_time: string | null
  end_time: string | null
  git_branch: string | null
  turn_count: number
  preview: string
}

export interface ToolCall {
  id: number
  tool_name: string
  summary: string | null
  agent_prompt: string | null
  agent_result: string | null
  is_error: boolean
}

export interface Block {
  type: 'text' | 'thinking' | 'tool_use'
  text?: string | null
  tool_name?: string | null
  summary?: string | null
}

export interface Turn {
  id: number
  turn_index: number
  timestamp: string | null
  user_text: string | null
  assistant_blocks: Block[]
  tool_calls: ToolCall[]
}

export interface SearchHit {
  turn_id: number
  score: number
  session_id: string
  source: string
  project_name: string
  timestamp: string | null
  turn_index: number
  user_preview: string
  assistant_preview: string
  tool_names: string[]
}

export interface SearchResponse {
  hits: SearchHit[]
  mode_used: string
  elapsed_ms: number
}

export interface SessionDetail {
  session: Session
  turns: Turn[]
}

export interface Stats {
  session_count: number
  turn_count: number
  has_vectors: boolean
  db_size_bytes: number
}

const BASE = ''

async function get<T>(path: string): Promise<T> {
  const res = await fetch(BASE + path)
  if (!res.ok) throw new Error(`GET ${path}: ${res.status}`)
  return res.json()
}

export async function getSessions(params: {
  source?: string
  project?: string
  branch?: string
  date_from?: string
  date_to?: string
}): Promise<Session[]> {
  const qs = new URLSearchParams()
  if (params.source) qs.set('source', params.source)
  if (params.project) qs.set('project', params.project)
  if (params.branch) qs.set('branch', params.branch)
  if (params.date_from) qs.set('date_from', params.date_from)
  if (params.date_to) qs.set('date_to', params.date_to)
  const q = qs.toString()
  return get(`/api/sessions${q ? '?' + q : ''}`)
}

export async function getSessionTurns(sessionId: string): Promise<SessionDetail> {
  return get(`/api/sessions/${sessionId}/turns`)
}

export async function search(req: {
  query: string
  mode?: string
  limit?: number
  project?: string
  source?: string
}): Promise<SearchResponse> {
  const res = await fetch(BASE + '/api/search', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  })
  if (!res.ok) throw new Error(`POST /api/search: ${res.status}`)
  return res.json()
}

export async function getProjects(): Promise<string[]> {
  return get('/api/projects')
}

export async function getBranches(): Promise<string[]> {
  return get('/api/branches')
}

export async function getStats(): Promise<Stats> {
  return get('/api/stats')
}
