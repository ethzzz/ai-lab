// 后端响应类型定义（与 app/ 各 router/store 的返回结构精确对齐）。

export type ViewKey = 'chat' | 'agent' | 'resume' | 'cmdgen'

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
