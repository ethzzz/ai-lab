// 后端响应类型定义（与 app/ 各 router/store 的返回结构精确对齐）。

export type ViewKey = 'chat' | 'study' | 'agent' | 'resume' | 'cmdgen'

// ---------- 通用 / 聊天 ----------
export interface Template { key: string; label: string }
export interface ModelsResp { model: string; templates: Template[] }
export interface ChatMessage { role: 'user' | 'assistant'; content: string }

// ---------- 会话持久化 ----------
export interface Session { id: number; title: string; created_at: string; updated_at: string }
export interface StoredMessage { role: string; content: string }

// ---------- ReAct Agent 工作台 ----------
export interface AgentToolMeta {
  name: string
  label: string
  category: string
  description: string
  parameters: Record<string, unknown>
}
export interface AgentPreset {
  title: string
  prompt: string
}
export interface AgentToolsResp {
  model: string
  tools: AgentToolMeta[]
  presets: AgentPreset[]
}
export interface AgentUsage {
  prompt_tokens?: number
  completion_tokens?: number
  total_tokens?: number
  cached_tokens?: number
}
export interface AgentToolCallRecord {
  call_id: string
  name: string
  arguments: string
  ok?: boolean
  output?: string
  elapsed_ms?: number
  pending?: boolean
}
export interface AgentStepRecord {
  step: number
  thought: string
  llm_ms?: number
  usage?: AgentUsage
  calls: AgentToolCallRecord[]
  is_final?: boolean
  pending?: boolean
}
export interface AgentHistoryItem {
  id: number
  task: string
  status: string
  steps_count: number
  tool_calls_count: number
  total_ms: number
  model: string
  created_at: string
}
export interface AgentRunDetail {
  id: number
  task: string
  system_prompt: string
  enabled_tools: string[]
  steps: AgentStepRecord[]
  answer: string
  status: string
  steps_count: number
  tool_calls_count: number
  total_ms: number
  usage: AgentUsage
  model: string
  created_at: string
}
export type AgentSseEvent =
  | { type: 'run_start'; max_steps: number; enabled_tools: string[] }
  | { type: 'step_start'; step: number }
  | { type: 'thought'; step: number; content: string; elapsed_ms: number; usage?: AgentUsage }
  | { type: 'tool_call'; step: number; call_id: string; name: string; arguments: string }
  | { type: 'tool_result'; step: number; call_id: string; name: string; ok: boolean; output: string; elapsed_ms: number }
  | { type: 'final_answer'; step: number; content: string; elapsed_ms: number; usage?: AgentUsage }
  | { type: 'answer_delta'; delta: string }
  | { type: 'done'; id?: number; steps_used: number; tool_calls_count: number; total_ms: number; usage?: AgentUsage }
  | { type: 'error'; error: string }

// ---------- 简历优化 ----------
export interface ResumeSegment {
  section?: string
  original?: string
  optimized?: string
  reason?: string
}
export interface ResumeParseResp { ok: boolean; title: string; text: string; chars: number }
export interface ResumeOptimizeResp { id: number; summary: string; segments: ResumeSegment[] }
export interface ResumeHistoryItem {
  id: number; title: string; source_name: string; model: string
  created_at: string; segment_count: number
}
export interface ResumeDetail {
  id: number; title: string; source_name: string; raw_text: string; model: string
  created_at: string; summary: string; segments: ResumeSegment[]
}

// ---------- 伴学导师（Study Copilot） ----------
export interface StudyCategoryStat {
  name: string
  count: number
}
export interface StudyKbStats {
  docs_count: number
  parents_count: number
  chunks_count: number
  embedded_chunks: number
  embed_model: string
  last_ingested_at: string
  categories: StudyCategoryStat[]
}
export interface StudyPreset {
  title: string
  category: string
  query: string
}
export interface StudyEvalSummary {
  id?: number
  dataset_version: string
  created_at: string
  configs_count: number
  best_label: string
  best_recall_at_5?: number | null
  best_mrr?: number | null
  best_refusal_rate?: number | null
}
export interface StudyEvalConfigMetrics {
  total_cases: number
  in_domain_cases: number
  ood_cases: number
  recall_at_1: number
  recall_at_3: number
  recall_at_5: number
  mrr: number
  refusal_rate: number
  false_refusal_rate: number
  avg_ms: number
  by_bucket?: Record<string, { count: number; recall_at_1?: number; recall_at_5?: number; mrr?: number; refusal_rate?: number }>
}
export interface StudyEvalConfigRow {
  key: string
  label: string
  metrics: StudyEvalConfigMetrics
}
export interface StudyEvalLatestResp {
  eval: {
    id: number
    dataset_version: string
    config: { kb_docs?: number; kb_chunks?: number; kb_embedded_chunks?: number; with_llm?: boolean }
    configs: StudyEvalConfigRow[]
    created_at: string
  } | null
}
export type StudyRerankMode = 'heuristic' | 'llm'
export interface StudyToolCall {
  call_id: string
  name: string
  risk?: 'READ_ONLY' | 'WRITE_CONFIRM'
  args?: Record<string, unknown>
  ok?: boolean
  rejected?: boolean
  deduplicated?: boolean
  summary?: string
  ms?: number
  result?: Record<string, unknown>
}
export interface StudyQuizCard {
  question: string
  options: string[]
  answer_index: number
  explanation: string
  source_title?: string
  source_url?: string
}
export interface StudyFlashcardDraft {
  title: string
  question: string
  answer: string
  body?: string
  tags: string[]
  source_url?: string
}
export interface StudyPendingApproval {
  run_id: string
  version: number
  action_type: string
  tool_name?: string
  call_id?: string
  idempotency_key: string
  items: StudyFlashcardDraft[]
}
export type StudyMemoryCategory = 'weak_point' | 'mastered' | 'preference' | 'goal'
export interface StudyMemoryItem {
  memory_id: string
  uid?: string
  category: StudyMemoryCategory | string
  topic: string
  content: string
  importance: number
  source_run_id: string
  valid_from: string
  superseded_at: string
  superseded_by: string
  updated_at: string
}
export interface StudyMemoryCounts {
  active: number
  superseded: number
}
export interface StudyMemoriesResp {
  items: StudyMemoryItem[]
  counts: StudyMemoryCounts
}
export interface StudyContextStats {
  prefix_hash?: string
  budget_tokens?: number
  tokens_before?: number
  tokens_after?: number
  usage_ratio?: number
  masked_observations?: number
  compacted_blocks?: number
  orphan_tools_removed?: number
  memories_attached?: number
  guardrail_reason?: string
  citation_audit?: {
    max_ref?: number
    total_refs?: number
    valid_refs?: number
    invalid_refs_removed?: number[]
    faithfulness_ok?: boolean
  }
}
export interface StudyDiagSummary {
  total_runs: number
  grounded_rate: number
  guardrail_blocks: number
  invalid_citations_removed: number
  avg_ttft_ms: number
  p95_ttft_ms: number
  avg_total_ms: number
  total_prompt_tokens: number
  total_cached_tokens: number
  total_completion_tokens: number
  total_tokens: number
  overall_cache_hit_rate: number
  est_total_cost_cny: number
  est_cache_savings_cny: number
}
export interface StudyDiagTraceRow {
  id: number
  run_uuid: string
  session_id: number
  query: string
  category: string
  retrieval_mode: string
  status: string
  grounded: boolean
  ttft_ms: number
  total_ms: number
  timings: { retrieve_ms: number; tool_ms: number; generate_ms: number; other_ms: number }
  prompt_tokens: number
  cached_tokens: number
  completion_tokens: number
  total_tokens: number
  cache_hit_rate: number
  est_cost_cny: number
  memories_attached: number
  masked_observations: number
  compacted_blocks: number
  invalid_citations_removed: number
  guardrail_reason: string
  tools: string[]
  created_at: string
}
export interface StudyDiagM6Eval {
  id: number
  dataset_version: string
  created_at: string
  trajectory: {
    total_cases?: number
    trials_k?: number
    tool_f1?: number
    order_match_rate?: number
    faithfulness_rate?: number
    pass_power_k?: number
  }
  redteam: {
    total_vectors?: number
    blocked_count?: number
    block_rate?: number
    all_blocked?: boolean
    checks?: Array<{ id: string; name: string; blocked: boolean; defense: string }>
  }
}
export interface StudyDiagnosticsResp {
  summary: StudyDiagSummary
  quota?: {
    day?: string
    remaining?: {
      userRequests?: number | null
      userTokens?: number | null
    }
    limits?: {
      requestsPerUser?: number
      tokensPerUser?: number
    }
  } | null
  runs: StudyDiagTraceRow[]
  rag_eval_trend: Array<{
    id: number
    dataset_version: string
    created_at: string
    best_label: string
    recall_at_5?: number | null
    mrr?: number | null
    refusal_rate?: number | null
    avg_ms?: number | null
  }>
  m6_eval: StudyDiagM6Eval | null
}
export interface StudyChapterContext {
  module_code?: string
  module_title?: string
  stage_name?: string
  chapter_title?: string
  article_url?: string
  excerpt?: string
}
export interface StudySessionItem {
  id: number
  title: string
  category: string
  chapter_context?: StudyChapterContext
  turns_count: number
  has_pending_approval?: boolean
  created_at: string
  updated_at: string
}
export interface StudySessionDetail extends StudySessionItem {
  runs: StudyRunDetail[]
}
export interface StudyStatusResp {
  model: string
  fast_model: string
  retrieval_mode: 'bm25' | 'multi_rrf' | 'hybrid'
  rerank_mode?: StudyRerankMode | string
  agent_enabled?: boolean
  memory_enabled?: boolean
  context_budget_tokens?: number
  memories_summary?: StudyMemoryCounts
  embed_configured: boolean
  kb: StudyKbStats
  eval_summary?: StudyEvalSummary | null
  presets: StudyPreset[]
}
export interface StudyHit {
  ref: number
  chunk_id: string
  parent_id: string
  slug: string
  title: string
  category: string
  heading_path: string
  anchor: string
  url: string
  score: number
  channel: string
  snippet: string
}
export interface StudyStepRecord {
  stage: string
  label: string
  ms?: number
  mode?: string
  grounded?: boolean
  hits_count?: number
}
export interface StudyHistoryItem {
  id: number
  run_uuid?: string
  query: string
  category: string
  retrieval_mode: string
  grounded: number | boolean
  status: string
  version?: number
  ttft_ms: number
  total_ms: number
  cached_tokens?: number
  model: string
  created_at: string
}
export interface StudyRunDetail {
  id: number
  run_uuid?: string
  thread_id?: string
  session_id?: number
  query: string
  category: string
  retrieval_mode: string
  grounded: boolean
  steps: StudyStepRecord[]
  citations: StudyHit[]
  tool_calls?: StudyToolCall[]
  quizzes?: StudyQuizCard[]
  pending_approval?: StudyPendingApproval | null
  answer: string
  status: string
  version?: number
  ttft_ms: number
  total_ms: number
  usage: AgentUsage
  cached_tokens?: number
  context_stats?: StudyContextStats
  model: string
  created_at: string
}
export type StudySseEvent =
  | { type: 'run_started'; run_id: string; session_id?: number; model: string; mode?: string }
  | {
      type: 'step_status'
      stage: string
      label: string
      ms?: number
      mode?: string
      grounded?: boolean
      hits_count?: number
    }
  | {
      type: 'retrieval'
      mode: string
      rerank_mode?: string
      rewritten_query?: string
      grounded: boolean
      ms: number
      hits: StudyHit[]
    }
  | {
      type: 'tool_call'
      call_id: string
      name: string
      risk?: 'READ_ONLY' | 'WRITE_CONFIRM'
      args?: Record<string, unknown>
    }
  | {
      type: 'tool_result'
      call_id: string
      name: string
      ok: boolean
      rejected?: boolean
      deduplicated?: boolean
      summary: string
      ms?: number
      result?: Record<string, unknown>
    }
  | { type: 'quiz_cards'; quizzes: StudyQuizCard[] }
  | ({ type: 'approval_required' } & StudyPendingApproval)
  | { type: 'token'; delta: string }
  | {
      type: 'done'
      id?: number
      run_id: string
      session_id?: number
      status?: string
      grounded: boolean
      retrieval_mode: string
      rerank_mode?: string
      rewritten_query?: string
      ttft_ms: number
      total_ms: number
      usage?: AgentUsage
      cached_tokens?: number
      context_stats?: StudyContextStats
    }
  | { type: 'error'; code?: string; message?: string; error?: string; retryable?: boolean }

// ---------- 命令获取 ----------
export interface CmdParam { flag: string; desc: string }
export interface CmdPlatform {
  os: string; shell?: string; command: string; params?: CmdParam[]; note?: string
}
export interface CmdGenerateResp { id: number; intent: string; platforms: CmdPlatform[] }
export interface CmdHistoryItem {
  id: number; query: string; intent: string; model: string
  created_at: string; platform_count: number
}
export interface CmdDetail {
  id: number; query: string; intent: string; model: string
  created_at: string; platforms: CmdPlatform[]
}
