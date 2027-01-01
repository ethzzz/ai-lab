// Study Copilot API（相对路径 api/study/...，经 nginx /ailab/ 剥离前缀命中 ai-lab :8002）。
import { apiJson, gotoLogin } from './client'
import type {
  ChatMessage,
  StudyChapterContext,
  StudyDiagnosticsResp,
  StudyEvalLatestResp,
  StudyFlashcardDraft,
  StudyHistoryItem,
  StudyMemoriesResp,
  StudyMemoryCategory,
  StudyMemoryCounts,
  StudyMemoryItem,
  StudyRerankMode,
  StudyRunDetail,
  StudySessionDetail,
  StudySessionItem,
  StudySseEvent,
  StudyStatusResp,
} from './types'

export function getStudyStatus(): Promise<StudyStatusResp> {
  return apiJson<StudyStatusResp>('api/study/status')
}

export function getLatestStudyEval(): Promise<StudyEvalLatestResp> {
  return apiJson<StudyEvalLatestResp>('api/study/eval/latest')
}

export function getStudyDiagnostics(limit = 25): Promise<StudyDiagnosticsResp> {
  return apiJson<StudyDiagnosticsResp>(`api/study/diagnostics?limit=${limit}`)
}

export function listStudyHistory(): Promise<{ items: StudyHistoryItem[] }> {
  return apiJson<{ items: StudyHistoryItem[] }>('api/study/history')
}

export function getStudyHistory(id: number): Promise<StudyRunDetail> {
  return apiJson<StudyRunDetail>('api/study/history/' + id)
}

export function deleteStudyHistory(id: number): Promise<{ ok: boolean }> {
  return apiJson<{ ok: boolean }>('api/study/history/' + id, { method: 'DELETE' })
}

export function listStudySessions(): Promise<{ items: StudySessionItem[] }> {
  return apiJson<{ items: StudySessionItem[] }>('api/study/sessions')
}

export function getStudySession(id: number): Promise<StudySessionDetail> {
  return apiJson<StudySessionDetail>('api/study/sessions/' + id)
}

export function deleteStudySession(id: number): Promise<{ ok: boolean }> {
  return apiJson<{ ok: boolean }>('api/study/sessions/' + id, { method: 'DELETE' })
}

export function batchDeleteStudySessions(ids: number[]): Promise<{ ok: boolean; deleted: number }> {
  return apiJson<{ ok: boolean; deleted: number }>('api/study/sessions/batch-delete', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ids }),
  })
}

export function listStudyMemories(includeHistory = false): Promise<StudyMemoriesResp> {
  const qs = includeHistory ? '?include_history=1' : ''
  return apiJson<StudyMemoriesResp>('api/study/memories' + qs)
}

export function createStudyMemory(payload: {
  category: StudyMemoryCategory
  topic: string
  content: string
  importance?: number
}): Promise<{ ok: boolean; items: StudyMemoryItem[]; counts: StudyMemoryCounts }> {
  return apiJson<{ ok: boolean; items: StudyMemoryItem[]; counts: StudyMemoryCounts }>('api/study/memories', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export function deleteStudyMemory(
  memoryId: string,
): Promise<{ ok: boolean; memory_id: string; counts: StudyMemoryCounts }> {
  return apiJson<{ ok: boolean; memory_id: string; counts: StudyMemoryCounts }>(
    `api/study/memories/${encodeURIComponent(memoryId)}`,
    { method: 'DELETE' },
  )
}

export interface RunStudyPayload {
  query: string
  category: string
  top_k?: number
  session_id?: number | null
  chapter_context?: StudyChapterContext | null
  history?: ChatMessage[]
  rerank_mode?: StudyRerankMode
  agent_mode?: boolean
}

export interface ResumeStudyPayload {
  decision: 'approve' | 'edit_and_approve' | 'reject'
  edited_cards?: StudyFlashcardDraft[]
  reason?: string
  version: number
  idempotency_key: string
}

async function _consumeStudySse(
  url: string,
  body: unknown,
  onEvent: (ev: StudySseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  })
  if (res.status === 401) gotoLogin()
  if (!res.ok) {
    let msg = 'HTTP ' + res.status
    try {
      const j = (await res.json()) as { error?: string }
      if (j.error) msg = j.error
    } catch {
      /* ignore */
    }
    throw new Error(msg)
  }
  if (!res.body) throw new Error('当前浏览器不支持流式响应')

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    const parts = buf.split('\n\n')
    buf = parts.pop() ?? ''
    for (const part of parts) {
      const line = part.trim()
      if (!line.startsWith('data:')) continue
      const payload = line.slice(5).trim()
      if (!payload || payload === '[DONE]') continue
      const ev = JSON.parse(payload) as StudySseEvent
      if (ev.type === 'error') {
        throw new Error(ev.message || ev.error || '伴学问答执行失败')
      }
      onEvent(ev)
    }
  }
}

/** 发起标准化 SSE 伴学问答流，逐帧回调结构化事件。 */
export function streamStudyRun(
  body: RunStudyPayload,
  onEvent: (ev: StudySseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return _consumeStudySse('api/study/runs', body, onEvent, signal)
}

/** 提交 HITL 人工审批决定，从 SQLite Checkpoint 原地恢复执行。 */
export function streamStudyResume(
  runId: string,
  body: ResumeStudyPayload,
  onEvent: (ev: StudySseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return _consumeStudySse(`api/study/runs/${encodeURIComponent(runId)}/resume`, body, onEvent, signal)
}
