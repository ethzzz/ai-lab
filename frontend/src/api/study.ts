// Study Copilot API（相对路径 api/study/...，经 nginx /ailab/ 剥离前缀命中 ai-lab :8002）。
import { apiJson, gotoLogin } from './client'
import type {
  ChatMessage,
  StudyEvalLatestResp,
  StudyHistoryItem,
  StudyRerankMode,
  StudyRunDetail,
  StudySseEvent,
  StudyStatusResp,
} from './types'

export function getStudyStatus(): Promise<StudyStatusResp> {
  return apiJson<StudyStatusResp>('api/study/status')
}

export function getLatestStudyEval(): Promise<StudyEvalLatestResp> {
  return apiJson<StudyEvalLatestResp>('api/study/eval/latest')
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

export interface RunStudyPayload {
  query: string
  category: string
  top_k?: number
  history?: ChatMessage[]
  rerank_mode?: StudyRerankMode
}

/** 发起标准化 SSE 伴学问答流，逐帧回调结构化事件。 */
export async function streamStudyRun(
  body: RunStudyPayload,
  onEvent: (ev: StudySseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch('api/study/runs', {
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
