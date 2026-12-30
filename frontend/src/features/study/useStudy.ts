import { useCallback, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'

import {
  deleteStudyHistory,
  getLatestStudyEval,
  getStudyHistory,
  getStudyStatus,
  listStudyHistory,
  streamStudyRun,
} from '../../api/study'
import type {
  AgentUsage,
  ChatMessage,
  StudyEvalLatestResp,
  StudyHistoryItem,
  StudyHit,
  StudyRerankMode,
  StudySseEvent,
  StudyStatusResp,
  StudyStepRecord,
} from '../../api/types'
import { useHistory } from '../../hooks/useHistory'
import type { HistoryItemView } from '../../hooks/useHistory'

export type StudyPhase = 'idle' | 'running' | 'done' | 'stopped' | 'error'

export interface StudyMetrics {
  retrievalMode: string
  rerankMode?: string
  grounded: boolean
  ttftMs: number
  totalMs: number
  usage: AgentUsage
}

export interface StudyTurn {
  localId: string
  runDbId: number | null
  query: string
  rewrittenQuery: string
  category: string
  phase: StudyPhase
  errorMsg: string
  steps: StudyStepRecord[]
  hits: StudyHit[]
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
  evalOpen: boolean
  evalLoading: boolean
  evalReport: StudyEvalLatestResp['eval']
  toggleEvalPanel: () => Promise<void>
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
  stopRun: () => void
  onKeyDown: (e: KeyboardEvent<HTMLTextAreaElement>) => void
  history: HistoryItemView[]
  reloadHistory: () => Promise<void>
  onOpenHistory: (id: number) => Promise<void>
  onDeleteHistory: (id: number) => Promise<void>
  onNew: () => void
}

let turnSeq = 0
function nextTurnId(): string {
  turnSeq += 1
  return `turn-${Date.now()}-${turnSeq}`
}

export function useStudy(): UseStudyResult {
  const [status, setStatus] = useState<StudyStatusResp | null>(null)
  const [category, setCategory] = useState<string>('all')
  const [rerankMode, setRerankMode] = useState<StudyRerankMode>('heuristic')
  const [evalOpen, setEvalOpen] = useState<boolean>(false)
  const [evalLoading, setEvalLoading] = useState<boolean>(false)
  const [evalReport, setEvalReport] = useState<StudyEvalLatestResp['eval']>(null)

  const [queryInput, setQueryInput] = useState<string>('')
  const [turns, setTurns] = useState<StudyTurn[]>([])
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null)
  const [phase, setPhase] = useState<StudyPhase>('idle')
  const [selectedRef, setSelectedRef] = useState<number | null>(null)
  const [activeId, setActiveId] = useState<number | null>(null)

  const loadedRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)
  const turnsRef = useRef<StudyTurn[]>([])
  turnsRef.current = turns

  const { items: history, reload: reloadHistory, remove } = useHistory<StudyHistoryItem>({
    list: listStudyHistory,
    remove: deleteStudyHistory,
    map: (it) => ({
      id: it.id,
      title: it.query || '未命名提问',
      tooltip: `${it.query} · ${it.retrieval_mode.toUpperCase()} · 首字 ${it.ttft_ms}ms · ${it.created_at}`,
    }),
    confirmText: '删除这条伴学记录？',
  })

  const ensureLoaded = useCallback(async () => {
    if (loadedRef.current) return
    try {
      const resp = await getStudyStatus()
      loadedRef.current = true
      setStatus(resp)
      if (resp.rerank_mode === 'llm' || resp.rerank_mode === 'heuristic') {
        setRerankMode(resp.rerank_mode)
      }
    } catch {
      /* 401 已由 client 统一跳转登录 */
    }
  }, [])

  const toggleEvalPanel = useCallback(async () => {
    if (evalOpen) {
      setEvalOpen(false)
      return
    }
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

  const patchTurn = useCallback((localId: string, updater: (prev: StudyTurn) => StudyTurn) => {
    setTurns((prev) => prev.map((t) => (t.localId === localId ? updater(t) : t)))
  }, [])

  const runQuery = useCallback(
    async (overrideQuery?: string, overrideCategory?: string, fresh?: boolean) => {
      const q = (overrideQuery ?? queryInput).trim()
      if (!q || phase === 'running') return
      const cat = overrideCategory ?? category
      if (overrideCategory !== undefined) setCategory(overrideCategory)
      setQueryInput('')

      // 构造最近 3 轮已完成对话作为多轮追问上下文（预设示例卡点击时 fresh=true 开启新线程）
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
      const newTurn: StudyTurn = {
        localId: tid,
        runDbId: null,
        query: q,
        rewrittenQuery: '',
        category: cat,
        phase: 'running',
        errorMsg: '',
        steps: [],
        hits: [],
        grounded: null,
        answer: '',
        metrics: null,
      }

      setTurns(fresh ? [newTurn] : [...prevTurns, newTurn])
      setActiveTurnId(tid)
      setSelectedRef(null)
      setActiveId(null)
      setPhase('running')

      const onEvent = (ev: StudySseEvent) => {
        switch (ev.type) {
          case 'run_started':
            break
          case 'step_status':
            patchTurn(tid, (t) => {
              const idx = t.steps.findIndex((s) => s.stage === ev.stage)
              const nextItem: StudyStepRecord = {
                stage: ev.stage,
                label: ev.label,
                ms: ev.ms,
                mode: ev.mode,
                grounded: ev.grounded,
                hits_count: ev.hits_count,
              }
              if (idx >= 0) {
                const copy = t.steps.slice()
                copy[idx] = nextItem
                return { ...t, steps: copy }
              }
              return { ...t, steps: [...t.steps, nextItem] }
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
          case 'token':
            patchTurn(tid, (t) => ({ ...t, answer: t.answer + ev.delta }))
            break
          case 'done':
            patchTurn(tid, (t) => ({
              ...t,
              runDbId: ev.id ?? t.runDbId,
              rewrittenQuery: ev.rewritten_query || t.rewrittenQuery,
              phase: 'done',
              metrics: {
                retrievalMode: ev.retrieval_mode,
                rerankMode: ev.rerank_mode,
                grounded: ev.grounded,
                ttftMs: ev.ttft_ms,
                totalMs: ev.total_ms,
                usage: ev.usage || {},
              },
            }))
            if (ev.id) setActiveId(ev.id)
            setPhase('done')
            void reloadHistory()
            break
          case 'error':
            patchTurn(tid, (t) => ({
              ...t,
              phase: 'error',
              errorMsg: ev.message || ev.error || '伴学问答失败',
            }))
            setPhase('error')
            break
        }
      }

      try {
        await streamStudyRun(
          {
            query: q,
            category: cat,
            top_k: 5,
            history: historyPayload.length ? historyPayload : undefined,
            rerank_mode: rerankMode,
          },
          onEvent,
          ctrl.signal,
        )
        patchTurn(tid, (t) => (t.phase === 'running' ? { ...t, phase: 'done' } : t))
        setPhase((cur) => (cur === 'running' ? 'done' : cur))
      } catch (err) {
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
    [queryInput, category, phase, rerankMode, patchTurn, reloadHistory],
  )

  const stopRun = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setPhase('stopped')
  }, [])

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
    abortRef.current?.abort()
    abortRef.current = null
    try {
      const detail = await getStudyHistory(id)
      const tid = `hist-${detail.id}`
      const turn: StudyTurn = {
        localId: tid,
        runDbId: detail.id,
        query: detail.query,
        rewrittenQuery: '',
        category: detail.category || 'all',
        phase: detail.status === 'error' ? 'error' : 'done',
        errorMsg: '',
        steps: detail.steps || [],
        hits: detail.citations || [],
        grounded: detail.grounded,
        answer: detail.answer || '',
        metrics: {
          retrievalMode: detail.retrieval_mode,
          grounded: detail.grounded,
          ttftMs: detail.ttft_ms,
          totalMs: detail.total_ms,
          usage: detail.usage || {},
        },
      }
      setActiveId(detail.id)
      setCategory(detail.category || 'all')
      setQueryInput('')
      setTurns([turn])
      setActiveTurnId(tid)
      setSelectedRef(turn.hits.length ? turn.hits[0].ref : null)
      setPhase(turn.phase)
    } catch {
      /* ignore */
    }
  }, [])

  const onDeleteHistory = useCallback(
    async (id: number) => {
      const ok = await remove(id)
      if (ok && activeId === id) {
        setActiveId(null)
      }
    },
    [remove, activeId],
  )

  const onNew = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setActiveId(null)
    setQueryInput('')
    setTurns([])
    setActiveTurnId(null)
    setSelectedRef(null)
    setPhase('idle')
  }, [])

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
    evalOpen,
    evalLoading,
    evalReport,
    toggleEvalPanel,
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
    stopRun,
    onKeyDown,
    history,
    reloadHistory,
    onOpenHistory,
    onDeleteHistory,
    onNew,
  }
}
