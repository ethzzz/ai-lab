import { useCallback, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'

import {
  deleteAgentHistory,
  getAgentHistory,
  getAgentTools,
  listAgentHistory,
  streamAgentRun,
} from '../../api/agent'
import type {
  AgentHistoryItem,
  AgentPreset,
  AgentSseEvent,
  AgentStepRecord,
  AgentToolMeta,
  AgentUsage,
} from '../../api/types'
import { useHistory } from '../../hooks/useHistory'
import type { HistoryItemView } from '../../hooks/useHistory'

export interface AgentRunMetrics {
  stepsUsed: number
  toolCallsCount: number
  totalMs: number
  usage: AgentUsage
}

export type RunPhase = 'idle' | 'running' | 'done' | 'stopped' | 'error'

export interface UseAgentResult {
  tools: AgentToolMeta[]
  presets: AgentPreset[]
  enabledTools: string[]
  maxSteps: number
  setMaxSteps: (n: number) => void
  systemPrompt: string
  setSystemPrompt: (v: string) => void
  taskInput: string
  setTaskInput: (v: string) => void
  activeTask: string
  phase: RunPhase
  errorMsg: string
  steps: AgentStepRecord[]
  answer: string
  metrics: AgentRunMetrics | null
  activeId: number | null
  schemaOpen: boolean
  setSchemaOpen: (v: boolean | ((p: boolean) => boolean)) => void
  promptOpen: boolean
  setPromptOpen: (v: boolean | ((p: boolean) => boolean)) => void
  ensureToolsLoaded: () => Promise<void>
  toggleTool: (name: string) => void
  enableAllTools: () => void
  disableAllTools: () => void
  runTask: (overrideTask?: string) => Promise<void>
  stopRun: () => void
  onKeyDown: (e: KeyboardEvent<HTMLTextAreaElement>) => void
  history: HistoryItemView[]
  reloadHistory: () => Promise<void>
  onOpenHistory: (id: number) => Promise<void>
  onDeleteHistory: (id: number) => Promise<void>
  onNew: () => void
}

export function useAgent(): UseAgentResult {
  const [tools, setTools] = useState<AgentToolMeta[]>([])
  const [presets, setPresets] = useState<AgentPreset[]>([])
  const [enabledTools, setEnabledTools] = useState<string[]>([])
  const [maxSteps, setMaxSteps] = useState<number>(5)
  const [systemPrompt, setSystemPrompt] = useState<string>('')
  const [taskInput, setTaskInput] = useState<string>('')
  const [activeTask, setActiveTask] = useState<string>('')
  const [phase, setPhase] = useState<RunPhase>('idle')
  const [errorMsg, setErrorMsg] = useState<string>('')
  const [steps, setSteps] = useState<AgentStepRecord[]>([])
  const [answer, setAnswer] = useState<string>('')
  const [metrics, setMetrics] = useState<AgentRunMetrics | null>(null)
  const [activeId, setActiveId] = useState<number | null>(null)
  const [schemaOpen, setSchemaOpen] = useState<boolean>(false)
  const [promptOpen, setPromptOpen] = useState<boolean>(false)

  const toolsLoadedRef = useRef(false)
  const toolsCustomizedRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)

  const { items: history, reload: reloadHistory, remove } = useHistory<AgentHistoryItem>({
    list: listAgentHistory,
    remove: deleteAgentHistory,
    map: (it) => ({
      id: it.id,
      title: it.task || '未命名任务',
      tooltip: `${it.task} · ${it.steps_count}步/${it.tool_calls_count}工具 · ${(it.total_ms / 1000).toFixed(1)}s · ${it.created_at}`,
    }),
    confirmText: '删除这条 Agent 执行记录？',
  })

  const ensureToolsLoaded = useCallback(async () => {
    if (toolsLoadedRef.current) return
    try {
      const resp = await getAgentTools()
      toolsLoadedRef.current = true
      setTools(resp.tools || [])
      setPresets(resp.presets || [])
      if (!toolsCustomizedRef.current) {
        setEnabledTools((resp.tools || []).map((t) => t.name))
      }
    } catch {
      /* 静默失败（401 在 apiJson 内自动跳转登录） */
    }
  }, [])

  const toggleTool = useCallback((name: string) => {
    toolsCustomizedRef.current = true
    setEnabledTools((prev) =>
      prev.includes(name) ? prev.filter((x) => x !== name) : [...prev, name],
    )
  }, [])

  const enableAllTools = useCallback(() => {
    toolsCustomizedRef.current = true
    setEnabledTools(tools.map((t) => t.name))
  }, [tools])

  const disableAllTools = useCallback(() => {
    toolsCustomizedRef.current = true
    setEnabledTools([])
  }, [])

  const handleSseEvent = useCallback(
    (ev: AgentSseEvent) => {
      switch (ev.type) {
        case 'run_start':
          break
        case 'step_start':
          setSteps((prev) => [
            ...prev,
            {
              step: ev.step,
              thought: '',
              calls: [],
              pending: true,
            },
          ])
          break
        case 'thought':
          setSteps((prev) =>
            prev.map((s) =>
              s.step === ev.step
                ? { ...s, thought: ev.content, llm_ms: ev.elapsed_ms, usage: ev.usage, pending: false }
                : s,
            ),
          )
          break
        case 'tool_call':
          setSteps((prev) =>
            prev.map((s) =>
              s.step === ev.step
                ? {
                    ...s,
                    pending: false,
                    calls: [
                      ...s.calls,
                      {
                        call_id: ev.call_id,
                        name: ev.name,
                        arguments: ev.arguments,
                        pending: true,
                      },
                    ],
                  }
                : s,
            ),
          )
          break
        case 'tool_result':
          setSteps((prev) =>
            prev.map((s) =>
              s.step === ev.step
                ? {
                    ...s,
                    calls: s.calls.map((c) =>
                      c.call_id === ev.call_id
                        ? {
                            ...c,
                            ok: ev.ok,
                            output: ev.output,
                            elapsed_ms: ev.elapsed_ms,
                            pending: false,
                          }
                        : c,
                    ),
                  }
                : s,
            ),
          )
          break
        case 'final_answer':
          setSteps((prev) =>
            prev.map((s) =>
              s.step === ev.step
                ? {
                    ...s,
                    llm_ms: ev.elapsed_ms,
                    usage: ev.usage,
                    is_final: true,
                    pending: false,
                  }
                : s,
            ),
          )
          setAnswer(ev.content)
          break
        case 'answer_delta':
          setAnswer((prev) => prev + ev.delta)
          break
        case 'done':
          setMetrics({
            stepsUsed: ev.steps_used,
            toolCallsCount: ev.tool_calls_count,
            totalMs: ev.total_ms,
            usage: ev.usage || {},
          })
          if (ev.id) setActiveId(ev.id)
          setPhase('done')
          void reloadHistory()
          break
        case 'error':
          setErrorMsg(ev.error)
          setPhase('error')
          break
      }
    },
    [reloadHistory],
  )

  const runTask = useCallback(
    async (overrideTask?: string) => {
      const target = (overrideTask !== undefined ? overrideTask : taskInput).trim()
      if (!target || phase === 'running') return
      if (overrideTask !== undefined) setTaskInput(overrideTask)

      abortRef.current?.abort()
      const ctrl = new AbortController()
      abortRef.current = ctrl

      setActiveTask(target)
      setActiveId(null)
      setPhase('running')
      setErrorMsg('')
      setSteps([])
      setAnswer('')
      setMetrics(null)

      try {
        await streamAgentRun(
          {
            task: target,
            enabled_tools: enabledTools,
            max_steps: maxSteps,
            system_prompt: systemPrompt,
          },
          handleSseEvent,
          ctrl.signal,
        )
        setPhase((prev) => (prev === 'running' ? 'done' : prev))
      } catch (e) {
        if (ctrl.signal.aborted || (e instanceof DOMException && e.name === 'AbortError')) {
          setSteps((prev) => prev.map((s) => ({ ...s, pending: false, calls: s.calls.map((c) => ({ ...c, pending: false })) })))
          setPhase('stopped')
        } else {
          setSteps((prev) => prev.map((s) => ({ ...s, pending: false, calls: s.calls.map((c) => ({ ...c, pending: false })) })))
          setErrorMsg(e instanceof Error ? e.message : String(e))
          setPhase('error')
        }
      } finally {
        if (abortRef.current === ctrl) abortRef.current = null
      }
    },
    [enabledTools, handleSseEvent, maxSteps, phase, systemPrompt, taskInput],
  )

  const stopRun = useCallback(() => {
    abortRef.current?.abort()
  }, [])

  const onKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
        e.preventDefault()
        if (phase !== 'running' && taskInput.trim()) {
          void runTask()
        }
      }
    },
    [phase, runTask, taskInput],
  )

  const onOpenHistory = useCallback(async (id: number) => {
    abortRef.current?.abort()
    try {
      const d = await getAgentHistory(id)
      setActiveId(d.id)
      setActiveTask(d.task || '')
      setTaskInput(d.task || '')
      setSystemPrompt(d.system_prompt || '')
      if (Array.isArray(d.enabled_tools)) {
        toolsCustomizedRef.current = true
        setEnabledTools(d.enabled_tools)
      }
      setSteps(d.steps || [])
      setAnswer(d.answer || '')
      setMetrics({
        stepsUsed: d.steps_count || (d.steps || []).length,
        toolCallsCount: d.tool_calls_count || 0,
        totalMs: d.total_ms || 0,
        usage: d.usage || {},
      })
      setErrorMsg('')
      setPhase(d.status === 'error' ? 'error' : 'done')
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
    [activeId, remove],
  )

  const onNew = useCallback(() => {
    abortRef.current?.abort()
    setActiveId(null)
    setActiveTask('')
    setTaskInput('')
    setSteps([])
    setAnswer('')
    setMetrics(null)
    setErrorMsg('')
    setPhase('idle')
  }, [])

  return {
    tools,
    presets,
    enabledTools,
    maxSteps,
    setMaxSteps,
    systemPrompt,
    setSystemPrompt,
    taskInput,
    setTaskInput,
    activeTask,
    phase,
    errorMsg,
    steps,
    answer,
    metrics,
    activeId,
    schemaOpen,
    setSchemaOpen,
    promptOpen,
    setPromptOpen,
    ensureToolsLoaded,
    toggleTool,
    enableAllTools,
    disableAllTools,
    runTask,
    stopRun,
    onKeyDown,
    history,
    reloadHistory,
    onOpenHistory,
    onDeleteHistory,
    onNew,
  }
}
