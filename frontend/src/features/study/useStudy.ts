import { useCallback, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'

import {
  deleteStudyHistory,
  getStudyHistory,
  getStudyStatus,
  listStudyHistory,
  streamStudyRun,
} from '../../api/study'
import type {
  AgentUsage,
  StudyHistoryItem,
  StudyHit,
  StudySseEvent,
  StudyStatusResp,
  StudyStepRecord,
} from '../../api/types'
import { useHistory } from '../../hooks/useHistory'
import type { HistoryItemView } from '../../hooks/useHistory'

export type StudyPhase = 'idle' | 'running' | 'done' | 'stopped' | 'error'

export interface StudyMetrics {
  retrievalMode: string
  grounded: boolean
  ttftMs: number
  totalMs: number
  usage: AgentUsage
}

export interface UseStudyResult {
  status: StudyStatusResp | null
  category: string
  setCategory: (cat: string) => void
  queryInput: string
  setQueryInput: (v: string) => void
  activeQuery: string
  phase: StudyPhase
  errorMsg: string
  steps: StudyStepRecord[]
  hits: StudyHit[]
  grounded: boolean | null
  selectedRef: number | null
  setSelectedRef: (ref: number | null) => void
  answer: string
  metrics: StudyMetrics | null
  activeId: number | null
  ensureLoaded: () => Promise<void>
  runQuery: (overrideQuery?: string, overrideCategory?: string) => Promise<void>
  stopRun: () => void
  onKeyDown: (e: KeyboardEvent<HTMLTextAreaElement>) => void
  history: HistoryItemView[]
  reloadHistory: () => Promise<void>
  onOpenHistory: (id: number) => Promise<void>
  onDeleteHistory: (id: number) => Promise<void>
  onNew: () => void
}

export function useStudy(): UseStudyResult {
  const [status, setStatus] = useState<StudyStatusResp | null>(null)
  const [category, setCategory] = useState<string>('all')
  const [queryInput, setQueryInput] = useState<string>('')
  const [activeQuery, setActiveQuery] = useState<string>('')
  const [phase, setPhase] = useState<StudyPhase>('idle')
  const [errorMsg, setErrorMsg] = useState<string>('')
  const [steps, setSteps] = useState<StudyStepRecord[]>([])
  const [hits, setHits] = useState<StudyHit[]>([])
  const [grounded, setGrounded] = useState<boolean | null>(null)
  const [selectedRef, setSelectedRef] = useState<number | null>(null)
  const [answer, setAnswer] = useState<string>('')
  const [metrics, setMetrics] = useState<StudyMetrics | null>(null)
  const [activeId, setActiveId] = useState<number | null>(null)

  const loadedRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)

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
    } catch {
      /* 401 已由 client 统一跳转登录 */
    }
  }, [])

  const handleEvent = useCallback(
    (ev: StudySseEvent) => {
      switch (ev.type) {
        case 'run_started':
          break
        case 'step_status':
          setSteps((prev) => {
            const idx = prev.findIndex((s) => s.stage === ev.stage)
            const nextItem: StudyStepRecord = {
              stage: ev.stage,
              label: ev.label,
              ms: ev.ms,
              mode: ev.mode,
              grounded: ev.grounded,
              hits_count: ev.hits_count,
            }
            if (idx >= 0) {
              const copy = prev.slice()
              copy[idx] = nextItem
              return copy
            }
            return [...prev, nextItem]
          })
          break
        case 'retrieval':
          setHits(ev.hits || [])
          setGrounded(ev.grounded)
          setSelectedRef(ev.hits && ev.hits.length > 0 ? ev.hits[0].ref : null)
          break
        case 'token':
          setAnswer((prev) => prev + ev.delta)
          break
        case 'done':
          setMetrics({
            retrievalMode: ev.retrieval_mode,
            grounded: ev.grounded,
            ttftMs: ev.ttft_ms,
            totalMs: ev.total_ms,
            usage: ev.usage || {},
          })
          if (ev.id) setActiveId(ev.id)
          setPhase('done')
          void reloadHistory()
          break
        case 'error':
          setErrorMsg(ev.message || ev.error || '伴学问答失败')
          setPhase('error')
          break
      }
    },
    [reloadHistory],
  )

  const runQuery = useCallback(
    async (overrideQuery?: string, overrideCategory?: string) => {
      const q = (overrideQuery ?? queryInput).trim()
      if (!q || phase === 'running') return
      const cat = overrideCategory ?? category
      if (overrideCategory !== undefined) setCategory(overrideCategory)
      if (overrideQuery !== undefined) setQueryInput(overrideQuery)

      abortRef.current?.abort()
      const ctrl = new AbortController()
      abortRef.current = ctrl

      setActiveQuery(q)
      setActiveId(null)
      setPhase('running')
      setErrorMsg('')
      setSteps([])
      setHits([])
      setGrounded(null)
      setSelectedRef(null)
      setAnswer('')
      setMetrics(null)

      try {
        await streamStudyRun(
          { query: q, category: cat, top_k: 5 },
          handleEvent,
          ctrl.signal,
        )
        setPhase((cur) => (cur === 'running' ? 'done' : cur))
      } catch (err) {
        if (ctrl.signal.aborted) {
          setPhase('stopped')
        } else {
          setErrorMsg(err instanceof Error ? err.message : String(err))
          setPhase('error')
        }
      } finally {
        if (abortRef.current === ctrl) abortRef.current = null
      }
    },
    [queryInput, category, phase, handleEvent],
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

  const onOpenHistory = useCallback(async (id: number) => {
    abortRef.current?.abort()
    abortRef.current = null
    try {
      const detail = await getStudyHistory(id)
      setActiveId(detail.id)
      setActiveQuery(detail.query)
      setQueryInput(detail.query)
      setCategory(detail.category || 'all')
      setSteps(detail.steps || [])
      setHits(detail.citations || [])
      setGrounded(detail.grounded)
      setSelectedRef(detail.citations?.length ? detail.citations[0].ref : null)
      setAnswer(detail.answer || '')
      setErrorMsg('')
      setPhase(detail.status === 'error' ? 'error' : 'done')
      setMetrics({
        retrievalMode: detail.retrieval_mode,
        grounded: detail.grounded,
        ttftMs: detail.ttft_ms,
        totalMs: detail.total_ms,
        usage: detail.usage || {},
      })
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : '加载历史记录失败')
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
    setActiveQuery('')
    setQueryInput('')
    setPhase('idle')
    setErrorMsg('')
    setSteps([])
    setHits([])
    setGrounded(null)
    setSelectedRef(null)
    setAnswer('')
    setMetrics(null)
  }, [])

  return {
    status,
    category,
    setCategory,
    queryInput,
    setQueryInput,
    activeQuery,
    phase,
    errorMsg,
    steps,
    hits,
    grounded,
    selectedRef,
    setSelectedRef,
    answer,
    metrics,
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
