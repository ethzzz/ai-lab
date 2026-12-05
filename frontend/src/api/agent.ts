// Agent 工作台 API（注意：所有路径不带前导斜杠，经 /ailab/ 相对命中 ai-lab :8002）。
import { apiJson, gotoLogin } from './client'
import type {
  AgentHistoryItem,
  AgentRunDetail,
  AgentSseEvent,
  AgentToolsResp,
} from './types'

export function getAgentTools(): Promise<AgentToolsResp> {
  return apiJson<AgentToolsResp>('api/agent/tools')
}

export function listAgentHistory(): Promise<{ items: AgentHistoryItem[] }> {
  return apiJson<{ items: AgentHistoryItem[] }>('api/agent/history')
}

export function getAgentHistory(id: number): Promise<AgentRunDetail> {
  return apiJson<AgentRunDetail>('api/agent/history/' + id)
}

export function deleteAgentHistory(id: number): Promise<{ ok: boolean }> {
  return apiJson<{ ok: boolean }>('api/agent/history/' + id, { method: 'DELETE' })
}

export interface RunAgentPayload {
  task: string
  enabled_tools: string[]
  max_steps: number
  system_prompt?: string
}

/**
 * 发起 SSE 多步 ReAct 执行，逐帧回调结构化事件。
 */
export async function streamAgentRun(
  body: RunAgentPayload,
  onEvent: (ev: AgentSseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch('api/agent/run', {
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
      const ev = JSON.parse(payload) as AgentSseEvent
      if (ev.type === 'error') throw new Error(ev.error || 'Agent 执行出错')
      onEvent(ev)
    }
  }
}
