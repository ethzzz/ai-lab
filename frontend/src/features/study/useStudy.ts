import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'

import {
  batchDeleteStudySessions,
  createStudyMemory,
  deleteStudyMemory,
  deleteStudySession,
  getLatestStudyEval,
  getStudyDiagnostics,
  getStudySession,
  getStudyStatus,
  listStudyMemories,
  listStudySessions,
  streamStudyResume,
  streamStudyRun,
} from '../../api/study'
import type {
  AgentUsage,
  ChatMessage,
  StudyChapterContext,
  StudyContextStats,
  StudyDiagnosticsResp,
  StudyEvalLatestResp,
  StudyFlashcardDraft,
  StudyHit,
  StudyMemoryCategory,
  StudyMemoryCounts,
  StudyMemoryItem,
  StudyPendingApproval,
  StudyQuizCard,
  StudyRerankMode,
  StudyRunDetail,
  StudySessionItem,
  StudySseEvent,
  StudyStatusResp,
  StudyStepRecord,
  StudyToolCall,
} from '../../api/types'
import { useHistory } from '../../hooks/useHistory'
import type { HistoryItemView } from '../../hooks/useHistory'
import {
  mergeApprovedFlashcardsIntoLocal,
  type NotelabMemoryItem,
  type NotelabTombstone,
} from '../../lib/notelabMemorySync'

export type StudyPhase = 'idle' | 'running' | 'waiting_approval' | 'done' | 'stopped' | 'error'

export interface StudyMetrics {
  retrievalMode: string
  rerankMode?: string
  grounded: boolean
  ttftMs: number
  totalMs: number
  usage: AgentUsage
  cachedTokens?: number
  contextStats?: StudyContextStats
}

export interface StudyTurn {
  localId: string
  runDbId: number | null
  runUuid: string
  query: string
  rewrittenQuery: string
  category: string
  phase: StudyPhase
  resuming: boolean
  errorMsg: string
  steps: StudyStepRecord[]
  hits: StudyHit[]
  toolCalls: StudyToolCall[]
  quizzes: StudyQuizCard[]
  pendingApproval: StudyPendingApproval | null
  localSyncedCount: number | null
  grounded: boolean | null
  answer: string
  metrics: StudyMetrics | null
}

export interface UseStudyResult {
  status: StudyStatusResp | null
  category: string
  setCategory: (cat: string) => void
  rerankMode: StudyRerankMode
  setRerankMode: (mode: StudyRerankMode) => void
  agentMode: boolean
  setAgentMode: (v: boolean) => void
  evalOpen: boolean
  evalLoading: boolean
  evalReport: StudyEvalLatestResp['eval']
  toggleEvalPanel: () => Promise<void>
  diagOpen: boolean
  diagLoading: boolean
  diagError: string
  diagData: StudyDiagnosticsResp | null
  toggleDiagPanel: () => Promise<void>
  refreshDiagnostics: () => Promise<void>
  memoryOpen: boolean
  memoryLoading: boolean
  memoryBusy: boolean
  memoryError: string
  showSuperseded: boolean
  memories: StudyMemoryItem[]
  memoryCounts: StudyMemoryCounts
  toggleMemoryPanel: () => Promise<void>
  refreshMemories: (includeHistory?: boolean) => Promise<void>
  setShowSuperseded: (v: boolean) => Promise<void>
  addManualMemory: (
    category: StudyMemoryCategory,
    topic: string,
    content: string,
    importance?: number,
  ) => Promise<boolean>
  forgetMemory: (memoryId: string) => Promise<void>
  chapterContext: StudyChapterContext | null
  clearChapterContext: () => void
  applyDeepLink: (search: string) => void
  queryInput: string
  setQueryInput: (v: string) => void
  turns: StudyTurn[]
  activeTurnId: string | null
  selectTurn: (localId: string, ref?: number | null) => void
  activeTurn: StudyTurn | null
  phase: StudyPhase
  hits: StudyHit[]
  grounded: boolean | null
  selectedRef: number | null
  setSelectedRef: (ref: number | null) => void
  activeId: number | null
  ensureLoaded: () => Promise<void>
  runQuery: (overrideQuery?: string, overrideCategory?: string, fresh?: boolean) => Promise<void>
  resumeApproval: (
    localId: string,
    decision: 'approve' | 'edit_and_approve' | 'reject',
    editedCards?: StudyFlashcardDraft[],
    reason?: string,
  ) => Promise<void>
  stopRun: () => void
  onKeyDown: (e: KeyboardEvent<HTMLTextAreaElement>) => void
  history: HistoryItemView[]
  reloadHistory: () => Promise<void>
  onOpenHistory: (id: number) => Promise<void>
  onDeleteHistory: (id: number) => Promise<void>
  onBatchDeleteHistory: (ids: number[]) => Promise<boolean>
  onBatchExportHistory: (ids: number[]) => Promise<boolean>
  onNew: () => void
}

let turnSeq = 0
function nextTurnId(): string {
  turnSeq += 1
  return `turn-${Date.now()}-${turnSeq}`
}

function runDetailToTurn(detail: StudyRunDetail): StudyTurn {
  const p: StudyPhase =
    detail.status === 'waiting_approval'
      ? 'waiting_approval'
      : detail.status === 'error'
        ? 'error'
        : 'done'
  return {
    localId: `hist-${detail.id}`,
    runDbId: detail.id,
    runUuid: detail.run_uuid || '',
    query: detail.query,
    rewrittenQuery: '',
    category: detail.category || 'all',
    phase: p,
    resuming: false,
    errorMsg: '',
    steps: detail.steps || [],
    hits: detail.citations || [],
    toolCalls: detail.tool_calls || [],
    quizzes: detail.quizzes || [],
    pendingApproval: detail.pending_approval || null,
    localSyncedCount: null,
    grounded: detail.grounded,
    answer: detail.answer || '',
    metrics: {
      retrievalMode: detail.retrieval_mode,
      grounded: detail.grounded,
      ttftMs: detail.ttft_ms,
      totalMs: detail.total_ms,
      usage: detail.usage || {},
      cachedTokens: detail.cached_tokens ?? detail.usage?.cached_tokens ?? 0,
      contextStats: detail.context_stats,
    },
  }
}

export function useStudy(): UseStudyResult {
  const [status, setStatus] = useState<StudyStatusResp | null>(null)
  const [category, setCategory] = useState<string>('all')
  const [rerankMode, setRerankMode] = useState<StudyRerankMode>('heuristic')
  const [agentMode, setAgentMode] = useState<boolean>(false)
  const [evalOpen, setEvalOpen] = useState<boolean>(false)
  const [evalLoading, setEvalLoading] = useState<boolean>(false)
  const [evalReport, setEvalReport] = useState<StudyEvalLatestResp['eval']>(null)

  const [diagOpen, setDiagOpen] = useState<boolean>(false)
  const [diagLoading, setDiagLoading] = useState<boolean>(false)
  const [diagError, setDiagError] = useState<string>('')
  const [diagData, setDiagData] = useState<StudyDiagnosticsResp | null>(null)

  const [memoryOpen, setMemoryOpen] = useState<boolean>(false)
  const [memoryLoading, setMemoryLoading] = useState<boolean>(false)
  const [memoryBusy, setMemoryBusy] = useState<boolean>(false)
  const [memoryError, setMemoryError] = useState<string>('')
  const [showSuperseded, setShowSupersededState] = useState<boolean>(false)
  const [memories, setMemories] = useState<StudyMemoryItem[]>([])
  const [memoryCounts, setMemoryCounts] = useState<StudyMemoryCounts>({ active: 0, superseded: 0 })
  const [chapterContext, setChapterContext] = useState<StudyChapterContext | null>(null)

  const [queryInput, setQueryInput] = useState<string>('')
  const [turns, setTurns] = useState<StudyTurn[]>([])
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null)
  const [phase, setPhase] = useState<StudyPhase>('idle')
  const [selectedRef, setSelectedRef] = useState<number | null>(null)
  const [activeId, setActiveId] = useState<number | null>(null)

  const loadedRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)
  const memTimerRef = useRef<number | null>(null)
  const showSupersededRef = useRef(showSuperseded)
  showSupersededRef.current = showSuperseded
  const sessionIdRef = useRef<number | null>(null)
  sessionIdRef.current = activeId
  const chapterCtxRef = useRef<StudyChapterContext | null>(null)
  chapterCtxRef.current = chapterContext
  const lastDeepLinkRef = useRef<string>('')
  const tokenBufRef = useRef<{ tid: string; text: string }>({ tid: '', text: '' })
  const rafRef = useRef<number | null>(null)
  const turnsRef = useRef<StudyTurn[]>([])
  turnsRef.current = turns

  useEffect(() => {
    return () => {
      if (memTimerRef.current !== null) window.clearTimeout(memTimerRef.current)
      if (rafRef.current !== null) window.cancelAnimationFrame(rafRef.current)
    }
  }, [])

  const { items: history, reload: reloadHistory, remove } = useHistory<StudySessionItem>({
    list: listStudySessions,
    remove: deleteStudySession,
    map: (it) => ({
      id: it.id,
      title: `${it.has_pending_approval ? '⏸ ' : ''}${it.title || '未命名伴学会话'}`,
      tooltip: `${it.title} · ${it.turns_count || 1} 轮 · ${it.updated_at}`,
    }),
    confirmText: '删除整个伴学会话及其全部轮次？',
  })

  const ensureLoaded = useCallback(async () => {
    if (loadedRef.current) return
    try {
      const resp = await getStudyStatus()
      loadedRef.current = true
      setStatus(resp)
      if (resp.memories_summary) {
        setMemoryCounts(resp.memories_summary)
      }
      if (resp.rerank_mode === 'llm' || resp.rerank_mode === 'heuristic') {
        setRerankMode(resp.rerank_mode)
      }
    } catch {
      /* 401 已由 client 统一跳转登录 */
    }
  }, [])

  const refreshMemories = useCallback(async (includeHistory?: boolean) => {
    const withHistory = includeHistory ?? showSupersededRef.current
    setMemoryLoading(true)
    setMemoryError('')
    try {
      const resp = await listStudyMemories(withHistory)
      setMemories(resp.items || [])
      setMemoryCounts(resp.counts || { active: 0, superseded: 0 })
    } catch (err) {
      setMemoryError(err instanceof Error ? err.message : String(err))
    } finally {
      setMemoryLoading(false)
    }
  }, [])

  const toggleMemoryPanel = useCallback(async () => {
    if (memoryOpen) {
      setMemoryOpen(false)
      return
    }
    setEvalOpen(false)
    setDiagOpen(false)
    setMemoryOpen(true)
    await refreshMemories(showSupersededRef.current)
  }, [memoryOpen, refreshMemories])

  const setShowSuperseded = useCallback(
    async (v: boolean) => {
      setShowSupersededState(v)
      showSupersededRef.current = v
      await refreshMemories(v)
    },
    [refreshMemories],
  )

  const addManualMemory = useCallback(
    async (
      cat: StudyMemoryCategory,
      topic: string,
      content: string,
      importance = 4,
    ): Promise<boolean> => {
      const clean = content.trim()
      if (!clean) return false
      setMemoryBusy(true)
      setMemoryError('')
      try {
        await createStudyMemory({ category: cat, topic: topic.trim(), content: clean, importance })
        await refreshMemories(showSupersededRef.current)
        return true
      } catch (err) {
        setMemoryError(err instanceof Error ? err.message : String(err))
        return false
      } finally {
        setMemoryBusy(false)
      }
    },
    [refreshMemories],
  )

  const forgetMemory = useCallback(
    async (memoryId: string) => {
      if (!memoryId) return
      setMemoryBusy(true)
      setMemoryError('')
      try {
        await deleteStudyMemory(memoryId)
        await refreshMemories(showSupersededRef.current)
      } catch (err) {
        setMemoryError(err instanceof Error ? err.message : String(err))
      } finally {
        setMemoryBusy(false)
      }
    },
    [refreshMemories],
  )

  const toggleEvalPanel = useCallback(async () => {
    if (evalOpen) {
      setEvalOpen(false)
      return
    }
    setMemoryOpen(false)
    setDiagOpen(false)
    setEvalOpen(true)
    if (evalReport) return
    setEvalLoading(true)
    try {
      const resp = await getLatestStudyEval()
      setEvalReport(resp.eval)
    } catch {
      setEvalReport(null)
    } finally {
      setEvalLoading(false)
    }
  }, [evalOpen, evalReport])

  const refreshDiagnostics = useCallback(async () => {
    setDiagLoading(true)
    setDiagError('')
    try {
      const resp = await getStudyDiagnostics(25)
      setDiagData(resp)
    } catch (err) {
      setDiagError(err instanceof Error ? err.message : String(err))
    } finally {
      setDiagLoading(false)
    }
  }, [])

  const toggleDiagPanel = useCallback(async () => {
    if (diagOpen) {
      setDiagOpen(false)
      return
    }
    setEvalOpen(false)
    setMemoryOpen(false)
    setDiagOpen(true)
    await refreshDiagnostics()
  }, [diagOpen, refreshDiagnostics])

  const patchTurn = useCallback((localId: string, updater: (prev: StudyTurn) => StudyTurn) => {
    setTurns((prev) => prev.map((t) => (t.localId === localId ? updater(t) : t)))
  }, [])

  const flushTokenBuffer = useCallback(() => {
    if (rafRef.current !== null) {
      window.cancelAnimationFrame(rafRef.current)
      rafRef.current = null
    }
    const { tid, text } = tokenBufRef.current
    if (!tid || !text) return
    tokenBufRef.current = { tid: '', text: '' }
    patchTurn(tid, (t) => ({ ...t, answer: t.answer + text }))
  }, [patchTurn])

  const enqueueTokenDelta = useCallback(
    (tid: string, delta: string) => {
      if (!delta) return
      if (tokenBufRef.current.tid && tokenBufRef.current.tid !== tid) {
        flushTokenBuffer()
      }
      tokenBufRef.current = {
        tid,
        text: tokenBufRef.current.tid === tid ? tokenBufRef.current.text + delta : delta,
      }
      if (rafRef.current === null) {
        rafRef.current = window.requestAnimationFrame(() => {
          rafRef.current = null
          flushTokenBuffer()
        })
      }
    },
    [flushTokenBuffer],
  )

  const applySseEvent = useCallback(
    (tid: string, ev: StudySseEvent) => {
      switch (ev.type) {
        case 'run_started':
          if (ev.session_id) {
            setActiveId(ev.session_id)
            sessionIdRef.current = ev.session_id
          }
          patchTurn(tid, (t) => ({ ...t, runUuid: ev.run_id || t.runUuid }))
          break
        case 'step_status':
          patchTurn(tid, (t) => {
            const baseSteps = t.steps.filter((s) => s.stage !== 'connect')
            const idx = baseSteps.findIndex((s) => s.stage === ev.stage)
            const nextItem: StudyStepRecord = {
              stage: ev.stage,
              label: ev.label,
              ms: ev.ms,
              mode: ev.mode,
              grounded: ev.grounded,
              hits_count: ev.hits_count,
            }
            if (idx >= 0) {
              const copy = baseSteps.slice()
              copy[idx] = nextItem
              return { ...t, steps: copy }
            }
            return { ...t, steps: [...baseSteps, nextItem] }
          })
          break
        case 'retrieval':
          patchTurn(tid, (t) => ({
            ...t,
            hits: ev.hits || [],
            grounded: ev.grounded,
            rewrittenQuery: ev.rewritten_query || t.rewrittenQuery,
          }))
          setActiveTurnId(tid)
          setSelectedRef(ev.hits && ev.hits.length > 0 ? ev.hits[0].ref : null)
          break
        case 'tool_call':
          patchTurn(tid, (t) => {
            const exists = t.toolCalls.some((c) => c.call_id === ev.call_id)
            if (exists) return t
            return {
              ...t,
              toolCalls: [
                ...t.toolCalls,
                {
                  call_id: ev.call_id,
                  name: ev.name,
                  risk: ev.risk,
                  args: ev.args,
                },
              ],
            }
          })
          break
        case 'tool_result': {
          // 若是速查卡写入成功，立即将 written_items 同源 LWW 合并进本机 localStorage 并广播事件
          const resObj = ev.result as
            | { written_items?: NotelabMemoryItem[]; tombstones?: NotelabTombstone[] }
            | undefined
          let syncedTotal: number | null = null
          if (ev.ok && !ev.rejected && resObj?.written_items?.length) {
            syncedTotal = mergeApprovedFlashcardsIntoLocal(
              resObj.written_items,
              resObj.tombstones ?? [],
            )
          }
          patchTurn(tid, (t) => {
            const idx = t.toolCalls.findIndex((c) => c.call_id === ev.call_id)
            const updated: StudyToolCall = {
              ...(idx >= 0 ? t.toolCalls[idx] : { call_id: ev.call_id, name: ev.name }),
              ok: ev.ok,
              rejected: ev.rejected,
              deduplicated: ev.deduplicated,
              summary: ev.summary,
              ms: ev.ms,
              result: ev.result,
            }
            const nextCalls = idx >= 0 ? t.toolCalls.map((c, i) => (i === idx ? updated : c)) : [...t.toolCalls, updated]
            return {
              ...t,
              toolCalls: nextCalls,
              localSyncedCount: syncedTotal ?? t.localSyncedCount,
            }
          })
          break
        }
        case 'quiz_cards':
          patchTurn(tid, (t) => ({ ...t, quizzes: ev.quizzes || [] }))
          break
        case 'approval_required':
          flushTokenBuffer()
          patchTurn(tid, (t) => ({
            ...t,
            runUuid: ev.run_id || t.runUuid,
            phase: 'waiting_approval',
            pendingApproval: {
              run_id: ev.run_id,
              version: ev.version,
              action_type: ev.action_type,
              tool_name: ev.tool_name,
              call_id: ev.call_id,
              idempotency_key: ev.idempotency_key,
              items: ev.items || [],
            },
          }))
          setPhase('waiting_approval')
          break
        case 'token':
          enqueueTokenDelta(tid, ev.delta)
          break
        case 'done': {
          flushTokenBuffer()
          const nextPhase: StudyPhase = ev.status === 'waiting_approval' ? 'waiting_approval' : 'done'
          patchTurn(tid, (t) => ({
            ...t,
            runDbId: ev.id ?? t.runDbId,
            runUuid: ev.run_id || t.runUuid,
            rewrittenQuery: ev.rewritten_query || t.rewrittenQuery,
            phase: nextPhase,
            resuming: false,
            pendingApproval: nextPhase === 'waiting_approval' ? t.pendingApproval : null,
            metrics: {
              retrievalMode: ev.retrieval_mode,
              rerankMode: ev.rerank_mode,
              grounded: ev.grounded,
              ttftMs: ev.ttft_ms,
              totalMs: ev.total_ms,
              usage: ev.usage || {},
              cachedTokens: ev.cached_tokens ?? ev.usage?.cached_tokens ?? 0,
              contextStats: ev.context_stats,
            },
          }))
          if (ev.session_id) {
            setActiveId(ev.session_id)
            sessionIdRef.current = ev.session_id
          }
          setPhase(nextPhase)
          void reloadHistory()
          if (nextPhase === 'done' && ev.grounded) {
            if (memTimerRef.current !== null) window.clearTimeout(memTimerRef.current)
            memTimerRef.current = window.setTimeout(() => {
              memTimerRef.current = null
              void refreshMemories(showSupersededRef.current)
            }, 3500)
          }
          break
        }
        case 'error':
          flushTokenBuffer()
          patchTurn(tid, (t) => ({
            ...t,
            phase: t.pendingApproval ? 'waiting_approval' : 'error',
            resuming: false,
            errorMsg: ev.message || ev.error || '伴学问答失败',
          }))
          setPhase('error')
          break
      }
    },
    [patchTurn, reloadHistory, refreshMemories, enqueueTokenDelta, flushTokenBuffer],
  )

  const runQuery = useCallback(
    async (overrideQuery?: string, overrideCategory?: string, fresh?: boolean) => {
      const q = (overrideQuery ?? queryInput).trim()
      if (!q || phase === 'running') return
      const cat = overrideCategory ?? category
      if (overrideCategory !== undefined) setCategory(overrideCategory)
      setQueryInput('')

      const prevTurns = fresh ? [] : turnsRef.current
      const historyPayload: ChatMessage[] = []
      for (const t of prevTurns.slice(-3)) {
        if (t.query && t.answer) {
          historyPayload.push({ role: 'user', content: t.query })
          historyPayload.push({ role: 'assistant', content: t.answer.slice(0, 480) })
        }
      }

      abortRef.current?.abort()
      const ctrl = new AbortController()
      abortRef.current = ctrl

      const tid = nextTurnId()
      const currentSessId = fresh ? null : sessionIdRef.current
      if (fresh) {
        setActiveId(null)
        sessionIdRef.current = null
      }
      const linkedChapter = chapterCtxRef.current
      const newTurn: StudyTurn = {
        localId: tid,
        runDbId: null,
        runUuid: '',
        query: q,
        rewrittenQuery: '',
        category: cat,
        phase: 'running',
        resuming: false,
        errorMsg: '',
        steps: [
          {
            stage: 'connect',
            label: linkedChapter?.chapter_title
              ? `已装载学习中心章节《${linkedChapter.chapter_title}》，正在发起检索…`
              : '正在连接 Haolo Space 伴学导师并检索知识库…',
          },
        ],
        hits: [],
        toolCalls: [],
        quizzes: [],
        pendingApproval: null,
        localSyncedCount: null,
        grounded: null,
        answer: '',
        metrics: null,
      }

      setTurns(fresh ? [newTurn] : [...prevTurns, newTurn])
      setActiveTurnId(tid)
      setSelectedRef(null)
      setPhase('running')

      try {
        await streamStudyRun(
          {
            query: q,
            category: cat,
            top_k: 5,
            session_id: currentSessId,
            chapter_context: linkedChapter,
            history: historyPayload.length ? historyPayload : undefined,
            rerank_mode: rerankMode,
            agent_mode: agentMode || undefined,
          },
          (ev) => applySseEvent(tid, ev),
          ctrl.signal,
        )
        flushTokenBuffer()
        patchTurn(tid, (t) => (t.phase === 'running' ? { ...t, phase: 'done' } : t))
        setPhase((cur) => (cur === 'running' ? 'done' : cur))
      } catch (err) {
        flushTokenBuffer()
        if (ctrl.signal.aborted) {
          patchTurn(tid, (t) => ({ ...t, phase: 'stopped' }))
          setPhase('stopped')
        } else {
          const msg = err instanceof Error ? err.message : String(err)
          patchTurn(tid, (t) => ({ ...t, phase: 'error', errorMsg: msg }))
          setPhase('error')
        }
      } finally {
        if (abortRef.current === ctrl) abortRef.current = null
      }
    },
    [queryInput, category, phase, rerankMode, agentMode, applySseEvent, patchTurn, flushTokenBuffer],
  )

  const resumeApproval = useCallback(
    async (
      localId: string,
      decision: 'approve' | 'edit_and_approve' | 'reject',
      editedCards?: StudyFlashcardDraft[],
      reason?: string,
    ) => {
      const target = turnsRef.current.find((t) => t.localId === localId)
      const pa = target?.pendingApproval
      if (!target || !pa || target.resuming) return

      patchTurn(localId, (t) => ({ ...t, resuming: true, errorMsg: '' }))
      setPhase('running')

      try {
        await streamStudyResume(
          pa.run_id || target.runUuid,
          {
            decision,
            edited_cards: editedCards,
            reason,
            version: pa.version,
            idempotency_key: pa.idempotency_key,
          },
          (ev) => applySseEvent(localId, ev),
        )
        patchTurn(localId, (t) => ({ ...t, resuming: false }))
        setPhase((cur) => (cur === 'running' ? 'done' : cur))
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err)
        patchTurn(localId, (t) => ({
          ...t,
          resuming: false,
          errorMsg: msg,
        }))
        setPhase('error')
      }
    },
    [applySseEvent, patchTurn],
  )

  const stopRun = useCallback(() => {
    flushTokenBuffer()
    abortRef.current?.abort()
    abortRef.current = null
    setPhase('stopped')
  }, [flushTokenBuffer])

  const onKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
        e.preventDefault()
        void runQuery()
      }
    },
    [runQuery],
  )

  const selectTurn = useCallback((localId: string, ref?: number | null) => {
    setActiveTurnId(localId)
    if (ref !== undefined) {
      setSelectedRef(ref)
    } else {
      const target = turnsRef.current.find((t) => t.localId === localId)
      setSelectedRef(target?.hits.length ? target.hits[0].ref : null)
    }
  }, [])

  const onOpenHistory = useCallback(async (id: number) => {
    flushTokenBuffer()
    abortRef.current?.abort()
    abortRef.current = null
    try {
      const detail = await getStudySession(id)
      const loadedTurns = (detail.runs || []).map(runDetailToTurn)
      const lastTurn = loadedTurns[loadedTurns.length - 1] ?? null
      const hasPending = loadedTurns.some((t) => t.phase === 'waiting_approval')
      const nextPhase: StudyPhase = hasPending
        ? 'waiting_approval'
        : lastTurn
          ? lastTurn.phase
          : 'idle'

      setActiveId(detail.id)
      sessionIdRef.current = detail.id
      setCategory(detail.category || 'all')
      setChapterContext(
        detail.chapter_context && detail.chapter_context.chapter_title ? detail.chapter_context : null,
      )
      setQueryInput('')
      setTurns(loadedTurns)
      setActiveTurnId(lastTurn?.localId ?? null)
      setSelectedRef(lastTurn?.hits.length ? lastTurn.hits[0].ref : null)
      setPhase(nextPhase)
    } catch {
      /* ignore */
    }
  }, [flushTokenBuffer])

  const onDeleteHistory = useCallback(
    async (id: number) => {
      const ok = await remove(id)
      if (ok && activeId === id) {
        setActiveId(null)
        sessionIdRef.current = null
        setTurns([])
        setActiveTurnId(null)
        setSelectedRef(null)
        setPhase('idle')
      }
    },
    [remove, activeId],
  )

  const onBatchDeleteHistory = useCallback(
    async (ids: number[]): Promise<boolean> => {
      if (!ids.length) return false
      if (!window.confirm(`确定批量删除选中的 ${ids.length} 个伴学会话？`)) return false
      try {
        await batchDeleteStudySessions(ids)
        if (activeId !== null && ids.includes(activeId)) {
          setActiveId(null)
          sessionIdRef.current = null
          setTurns([])
          setActiveTurnId(null)
          setSelectedRef(null)
          setPhase('idle')
        }
        await reloadHistory()
        return true
      } catch {
        return false
      }
    },
    [activeId, reloadHistory],
  )

  const onBatchExportHistory = useCallback(async (ids: number[]): Promise<boolean> => {
    if (!ids.length) return false
    try {
      const details = await Promise.all(ids.map((id) => getStudySession(id)))
      const blocks: string[] = [
        `# Haolo Space 伴学笔记导出（${new Date().toLocaleString()}）`,
        '',
      ]
      for (const s of details) {
        blocks.push(`## ${s.title}（${s.category === 'all' ? '全部路线' : s.category}）`)
        if (s.chapter_context?.chapter_title) {
          blocks.push(
            `> 联动章节：${s.chapter_context.module_title ? `${s.chapter_context.module_title} · ` : ''}${s.chapter_context.chapter_title}`,
          )
        }
        blocks.push('')
        for (const [idx, r] of (s.runs || []).entries()) {
          blocks.push(`### 第 ${idx + 1} 轮 · ${r.query}`)
          blocks.push('')
          blocks.push(r.answer || '（无回答内容）')
          blocks.push('')
          if (r.citations?.length) {
            blocks.push('**引用来源**：')
            for (const c of r.citations) {
              blocks.push(`- [${c.ref}] ${c.title}（${c.heading_path}） ${c.url}`)
            }
            blocks.push('')
          }
        }
        blocks.push('---', '')
      }
      const blob = new Blob([blocks.join('\n')], { type: 'text/markdown;charset=utf-8' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `haolo-study-notes-${new Date().toISOString().slice(0, 10)}.md`
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(url)
      return true
    } catch {
      return false
    }
  }, [])

  const clearChapterContext = useCallback(() => {
    setChapterContext(null)
    chapterCtxRef.current = null
  }, [])

  const applyDeepLink = useCallback((search: string) => {
    if (!search || search === lastDeepLinkRef.current) return
    const params = new URLSearchParams(search)
    const chapter = (params.get('chapter') || '').trim()
    const moduleTitle = (params.get('module') || '').trim()
    const moduleCode = (params.get('moduleCode') || '').trim()
    const stageName = (params.get('stage') || '').trim()
    const articleUrl = (params.get('url') || '').trim()
    const cat = (params.get('category') || '').trim()
    const presetQ = (params.get('q') || '').trim()
    if (!chapter && !moduleTitle && !cat && !presetQ) return
    lastDeepLinkRef.current = search

    if (cat) setCategory(cat)
    if (chapter || moduleTitle) {
      const nextCtx: StudyChapterContext = {
        module_code: moduleCode || undefined,
        module_title: moduleTitle || undefined,
        stage_name: stageName || undefined,
        chapter_title: chapter || undefined,
        article_url: articleUrl || undefined,
      }
      setChapterContext(nextCtx)
      chapterCtxRef.current = nextCtx
      setActiveId(null)
      sessionIdRef.current = null
      setTurns([])
      setActiveTurnId(null)
      setSelectedRef(null)
      setPhase('idle')
    }
    if (presetQ) setQueryInput(presetQ)
  }, [])

  const onNew = useCallback(() => {
    flushTokenBuffer()
    abortRef.current?.abort()
    abortRef.current = null
    setActiveId(null)
    sessionIdRef.current = null
    setQueryInput('')
    setTurns([])
    setActiveTurnId(null)
    setSelectedRef(null)
    setPhase('idle')
  }, [flushTokenBuffer])

  const activeTurn = useMemo(() => {
    if (!turns.length) return null
    return turns.find((t) => t.localId === activeTurnId) ?? turns[turns.length - 1]
  }, [turns, activeTurnId])

  return {
    status,
    category,
    setCategory,
    rerankMode,
    setRerankMode,
    agentMode,
    setAgentMode,
    evalOpen,
    evalLoading,
    evalReport,
    toggleEvalPanel,
    diagOpen,
    diagLoading,
    diagError,
    diagData,
    toggleDiagPanel,
    refreshDiagnostics,
    memoryOpen,
    memoryLoading,
    memoryBusy,
    memoryError,
    showSuperseded,
    memories,
    memoryCounts,
    toggleMemoryPanel,
    refreshMemories,
    setShowSuperseded,
    addManualMemory,
    forgetMemory,
    chapterContext,
    clearChapterContext,
    applyDeepLink,
    queryInput,
    setQueryInput,
    turns,
    activeTurnId,
    selectTurn,
    activeTurn,
    phase,
    hits: activeTurn?.hits ?? [],
    grounded: activeTurn?.grounded ?? null,
    selectedRef,
    setSelectedRef,
    activeId,
    ensureLoaded,
    runQuery,
    resumeApproval,
    stopRun,
    onKeyDown,
    history,
    reloadHistory,
    onOpenHistory,
    onDeleteHistory,
    onBatchDeleteHistory,
    onBatchExportHistory,
    onNew,
  }
}
