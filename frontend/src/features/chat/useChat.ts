import { useCallback, useEffect, useRef, useState } from 'react'
import type { RefObject } from 'react'

import {
  batchDeleteSessions,
  batchExportSessions,
  createSession,
  deleteSession as apiDeleteSession,
  getMessages,
  listSessions,
} from '../../api/sessions'
import type { ChatMessage, Session } from '../../api/types'
import { useHistory } from '../../hooks/useHistory'
import type { HistoryItemView } from '../../hooks/useHistory'
import { streamChat } from '../../lib/sse'

/** 视图层消息（含错误气泡、流式中的助手气泡），与上送后端的上下文分离。 */
export interface UiMessage {
  key: number
  role: 'user' | 'assistant' | 'error'
  content: string
  streaming?: boolean
}

export interface UseChatResult {
  msgs: UiMessage[]
  busy: boolean
  sessionId: number | null
  /** 首屏空态带快捷键提示；新建会话 / 打开空会话后与原页面一致只剩一行。 */
  fullHint: boolean
  input: string
  setInput: (v: string) => void
  send: (overrideText?: string) => void
  stop: () => void
  regenerate: () => void
  inputRef: RefObject<HTMLTextAreaElement | null>
  chatRef: RefObject<HTMLDivElement | null>
  sessions: HistoryItemView[]
  reloadSessions: () => Promise<void>
  onNewSession: () => void
  onOpenSession: (id: number) => void
  onDeleteSession: (id: number) => void
  onBatchDeleteSessions: (ids: number[]) => Promise<boolean>
  onBatchExportSessions: (ids: number[]) => Promise<boolean>
}

/**
 * 聊天 agent：多轮上下文（前端内存保存并全量上送，服务端同步落库）+ SSE 流式渲染 + 会话 CRUD。
 * 与原 index.html 的 messages / busy / currentSession 三个模块级变量一一对应，
 * 这里额外用 ref 镜像 busy / sessionId / ctx，避免异步流式回调读到过期闭包值。
 */
export function useChat(template: string): UseChatResult {
  const [msgs, setMsgs] = useState<UiMessage[]>([])
  const [busy, setBusyState] = useState(false)
  const [sessionId, setSessionId] = useState<number | null>(null)
  const [input, setInput] = useState('')
  const [fullHint, setFullHint] = useState(true)

  const inputRef = useRef<HTMLTextAreaElement | null>(null)
  const chatRef = useRef<HTMLDivElement | null>(null)
  const busyRef = useRef(false)
  const sessionRef = useRef<number | null>(null)
  const ctxRef = useRef<ChatMessage[]>([])
  const keyRef = useRef(0)
  const abortRef = useRef<AbortController | null>(null)

  const nextKey = (): number => (keyRef.current += 1)
  const setBusy = (v: boolean): void => {
    busyRef.current = v
    setBusyState(v)
  }
  const setSession = (id: number | null): void => {
    sessionRef.current = id
    setSessionId(id)
  }

  const { items: sessions, reload: reloadSessions, remove } = useHistory<Session>({
    list: listSessions,
    remove: apiDeleteSession,
    map: (s) => ({ id: s.id, title: s.title || '新会话', tooltip: s.title }),
    confirmText: '删除该会话及其全部消息？',
  })

  // 初始加载会话列表（等价原 loadSessions()）
  useEffect(() => {
    reloadSessions()
  }, [reloadSessions])

  // 每次消息变化后，仅当用户接近底部时自动跟随滚动（避免查看历史时强行拉回）
  useEffect(() => {
    const el = chatRef.current
    if (!el) return
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight
    if (dist < 160) {
      el.scrollTop = el.scrollHeight
    }
  }, [msgs])

  // 输入框清空后恢复初始高度
  useEffect(() => {
    const el = inputRef.current
    if (el && input === '') el.style.height = '44px'
  }, [input])

  /** 清空对话区（等价原 resetChatArea）。 */
  const resetChatArea = useCallback(() => {
    ctxRef.current = []
    setFullHint(false)
    setMsgs([])
  }, [])

  /** ＋ 新建会话：不立即建库，首次发送时才 POST api/sessions。 */
  const onNewSession = useCallback(() => {
    if (busyRef.current) return
    setSession(null)
    resetChatArea()
    reloadSessions()
    inputRef.current?.focus()
  }, [resetChatArea, reloadSessions])

  /** 切换会话：载入历史消息作为上下文并渲染。 */
  const onOpenSession = useCallback(
    async (id: number) => {
      if (busyRef.current || id === sessionRef.current) return
      try {
        const j = await getMessages(id)
        const ctx: ChatMessage[] = j.items
          .filter((m) => m.role === 'user' || m.role === 'assistant')
          .map((m) => ({ role: m.role as 'user' | 'assistant', content: m.content }))
        setSession(id)
        ctxRef.current = ctx
        setFullHint(false)
        setMsgs(ctx.map((m) => ({ key: nextKey(), role: m.role, content: m.content })))
        reloadSessions()
      } catch {
        /* 静默失败（401 已在 client 内跳转登录） */
      }
    },
    [reloadSessions],
  )

  /** 删除会话：流式进行中不允许删（等价原 busy 判断）。 */
  const onDeleteSession = useCallback(
    async (id: number) => {
      if (busyRef.current) return
      const confirmed = await remove(id)
      if (!confirmed) return
      if (id === sessionRef.current) {
        setSession(null)
        resetChatArea()
      }
    },
    [remove, resetChatArea],
  )

  /** 批量删除选中的会话及其消息。 */
  const onBatchDeleteSessions = useCallback(
    async (ids: number[]): Promise<boolean> => {
      if (busyRef.current || !ids.length) return false
      if (!window.confirm(`确认删除选中的 ${ids.length} 个会话及其全部消息？此操作不可撤销。`)) {
        return false
      }
      try {
        await batchDeleteSessions(ids)
        if (sessionRef.current !== null && ids.includes(sessionRef.current)) {
          setSession(null)
          resetChatArea()
        }
        await reloadSessions()
        return true
      } catch {
        return false
      }
    },
    [reloadSessions, resetChatArea],
  )

  /** 批量导出选中的会话为 Markdown 文件。 */
  const onBatchExportSessions = useCallback(async (ids: number[]): Promise<boolean> => {
    if (!ids.length) return false
    try {
      const res = await batchExportSessions(ids)
      const items = res.items || []
      if (!items.length) return false
      const md = items
        .map((s) => {
          const head = `# ${s.title || '新会话'}\n\n- 会话 ID: ${s.id}\n- 创建时间: ${s.created_at}\n- 更新时间: ${s.updated_at}\n`
          const body = s.messages.length
            ? s.messages
                .map((m) => `## ${m.role === 'user' ? '用户' : 'AI 助手'}\n\n${m.content}`)
                .join('\n\n')
            : '_（暂无消息）_'
          return `${head}\n${body}`
        })
        .join('\n\n---\n\n')
      const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const pad = (n: number) => String(n).padStart(2, '0')
      const d = new Date()
      const stamp = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}`
      const a = document.createElement('a')
      a.href = url
      a.download = `ai-lab-sessions-${stamp}.md`
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
      return true
    } catch {
      return false
    }
  }, [])

  /** 停止流式生成。 */
  const stop = useCallback(() => {
    abortRef.current?.abort()
  }, [])

  /** 核心流式请求执行器（供 send 与 regenerate 复用）。 */
  const runStream = useCallback(
    async (rollbackUserOnError: boolean) => {
      const aKey = nextKey()
      setMsgs((prev) => [...prev, { key: aKey, role: 'assistant', content: '', streaming: true }])

      const ctrl = new AbortController()
      abortRef.current = ctrl
      let answer = ''

      try {
        await streamChat(
          {
            messages: ctxRef.current,
            template: template || 'default',
            session_id: sessionRef.current,
          },
          (delta) => {
            answer += delta
            setMsgs((prev) => prev.map((m) => (m.key === aKey ? { ...m, content: answer } : m)))
          },
          ctrl.signal,
        )
        ctxRef.current = [...ctxRef.current, { role: 'assistant', content: answer }]
        setMsgs((prev) =>
          prev.map((m) => (m.key === aKey ? { ...m, content: answer, streaming: false } : m)),
        )
        reloadSessions()
      } catch (e) {
        const aborted = e instanceof DOMException && e.name === 'AbortError'
        if (aborted) {
          if (answer.trim()) {
            ctxRef.current = [...ctxRef.current, { role: 'assistant', content: answer }]
            setMsgs((prev) =>
              prev.map((m) =>
                m.key === aKey ? { ...m, content: answer + '\n\n*（已停止生成）*', streaming: false } : m,
              ),
            )
          } else {
            setMsgs((prev) => prev.filter((m) => m.key !== aKey))
          }
          reloadSessions()
        } else {
          if (rollbackUserOnError) {
            ctxRef.current = ctxRef.current.slice(0, -1)
          }
          const msg = e instanceof Error ? e.message : String(e)
          setMsgs((prev) => [
            ...prev.filter((m) => m.key !== aKey),
            { key: nextKey(), role: 'error', content: '请求失败：' + msg },
          ])
        }
      } finally {
        abortRef.current = null
        setBusy(false)
        inputRef.current?.focus()
      }
    },
    [reloadSessions, template],
  )

  /** 发送：SSE 流式增量渲染；支持传入快捷提示词直接发送。 */
  const send = useCallback(
    async (overrideText?: string) => {
      const content = (overrideText ?? input).trim()
      if (!content || busyRef.current) return
      setBusy(true)
      if (overrideText === undefined) setInput('')

      ctxRef.current = [...ctxRef.current, { role: 'user', content }]
      setMsgs((prev) => [...prev, { key: nextKey(), role: 'user', content }])

      // 发送后主动滚到底部
      requestAnimationFrame(() => {
        const el = chatRef.current
        if (el) el.scrollTop = el.scrollHeight
      })

      if (sessionRef.current === null) {
        try {
          const s = await createSession()
          setSession(s.id)
        } catch {
          /* 忽略建会话失败 */
        }
      }

      await runStream(true)
    },
    [input, runStream],
  )

  /** 重新生成最后一条 AI 回复。 */
  const regenerate = useCallback(async () => {
    if (busyRef.current) return
    // 找到最后一条 user 上下文
    while (ctxRef.current.length && ctxRef.current[ctxRef.current.length - 1].role !== 'user') {
      ctxRef.current = ctxRef.current.slice(0, -1)
    }
    if (!ctxRef.current.length) return
    setBusy(true)
    setMsgs((prev) => {
      const last = prev[prev.length - 1]
      if (last && (last.role === 'assistant' || last.role === 'error')) {
        return prev.slice(0, -1)
      }
      return prev
    })
    await runStream(false)
  }, [runStream])

  return {
    msgs,
    busy,
    sessionId,
    fullHint,
    input,
    setInput,
    send,
    stop,
    regenerate,
    inputRef,
    chatRef,
    sessions,
    reloadSessions,
    onNewSession,
    onOpenSession,
    onDeleteSession,
    onBatchDeleteSessions,
    onBatchExportSessions,
  }
}
