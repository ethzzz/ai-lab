import { useState } from 'react'

import type { AgentStepRecord, AgentToolCallRecord, AgentToolMeta } from '../../api/types'
import { copyText } from '../../lib/copy'
import { renderMd } from '../../lib/markdown'
import type { UseAgentResult } from './useAgent'

interface Props {
  a: UseAgentResult
  hidden: boolean
}

function prettyJson(raw?: string): string {
  if (!raw) return ''
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
}

function ToolCallCard({
  call,
  toolMeta,
}: {
  call: AgentToolCallRecord
  toolMeta?: AgentToolMeta
}) {
  const [expanded, setExpanded] = useState(true)
  const [copied, setCopied] = useState(false)

  const formattedArgs = prettyJson(call.arguments)
  const formattedOut = prettyJson(call.output)

  return (
    <div className={`ag-call ${call.pending ? 'is-pending' : call.ok === false ? 'is-err' : 'is-ok'}`}>
      <div className="ag-call-head" onClick={() => setExpanded((v) => !v)}>
        <span className="ag-call-toggle">{expanded ? '▾' : '▸'}</span>
        <span className="ag-call-label">{toolMeta ? toolMeta.label : '🔧 工具'}</span>
        <code className="ag-call-fn">{call.name}()</code>
        {call.pending ? (
          <span className="ag-badge pending">⏳ 执行中…</span>
        ) : call.ok === false ? (
          <span className="ag-badge err">✗ 返回异常</span>
        ) : (
          <span className="ag-badge ok">✓ Observation</span>
        )}
        {call.elapsed_ms !== undefined && (
          <span className="ag-call-ms">{call.elapsed_ms} ms</span>
        )}
      </div>

      {expanded && (
        <div className="ag-call-body">
          <div className="ag-io-block">
            <div className="ag-io-title">入参 Arguments</div>
            <pre className="ag-pre">{formattedArgs || '{}'}</pre>
          </div>
          {call.output !== undefined && (
            <div className="ag-io-block">
              <div className="ag-io-title-row">
                <span className="ag-io-title">观测结果 Observation</span>
                <button
                  type="button"
                  className="ag-mini-btn"
                  onClick={(e) => {
                    e.stopPropagation()
                    copyText(formattedOut, () => {
                      setCopied(true)
                      setTimeout(() => setCopied(false), 1500)
                    })
                  }}
                >
                  {copied ? '已复制' : '复制'}
                </button>
              </div>
              <pre className="ag-pre ag-obs">{formattedOut}</pre>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function StepNode({
  step,
  toolMap,
}: {
  step: AgentStepRecord
  toolMap: Map<string, AgentToolMeta>
}) {
  const stepTokens = step.usage?.total_tokens

  return (
    <div className={`ag-step ${step.pending ? 'is-pending' : ''} ${step.is_final ? 'is-final' : ''}`}>
      <div className="ag-step-rail">
        <span className="ag-step-dot">{step.step}</span>
        <span className="ag-step-line" />
      </div>

      <div className="ag-step-main">
        <div className="ag-step-head">
          <span className="ag-step-title">Step {step.step}</span>
          <span className="ag-step-kind">
            {step.pending
              ? '模型规划中…'
              : step.is_final
                ? '收敛生成最终结论'
                : `规划调用 ${step.calls.length} 个工具`}
          </span>
          <span className="ag-step-meta">
            {step.llm_ms !== undefined && <span>LLM {step.llm_ms} ms</span>}
            {stepTokens ? <span> · {stepTokens} tok</span> : null}
          </span>
        </div>

        {step.pending && !step.thought && step.calls.length === 0 && (
          <div className="ag-thought ag-skeleton">正在思考下一步行动与工具选择…</div>
        )}

        {step.thought && (
          <div className="ag-thought">
            <span className="ag-thought-tag">💭 Thought</span>
            <p>{step.thought}</p>
          </div>
        )}

        {step.calls.length > 0 && (
          <div className="ag-calls">
            {step.calls.map((c) => (
              <ToolCallCard key={c.call_id} call={c} toolMeta={toolMap.get(c.name)} />
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

export default function AgentView({ a, hidden }: Props) {
  const [ansCopied, setAnsCopied] = useState(false)
  const toolMap = new Map(a.tools.map((t) => [t.name, t]))
  const isIdle = a.phase === 'idle' && a.steps.length === 0 && !a.answer
  const running = a.phase === 'running'
  const totalCallsLive = a.steps.reduce((acc, s) => acc + s.calls.length, 0)

  return (
    <div id="agentView" className="view" hidden={hidden}>
      {/* 顶部工具开关与运行参数栏 */}
      <div className="ag-toolbar">
        <div className="ag-toolbar-row">
          <span className="ag-toolbar-label">
            🛠️ 可用工具 ({a.enabledTools.length}/{a.tools.length})
          </span>
          <div className="ag-tool-chips">
            {a.tools.map((t) => {
              const on = a.enabledTools.includes(t.name)
              return (
                <button
                  key={t.name}
                  type="button"
                  className={`ag-chip ${on ? 'active' : ''}`}
                  title={t.description}
                  disabled={running}
                  onClick={() => a.toggleTool(t.name)}
                >
                  <span>{t.label}</span>
                </button>
              )
            })}
          </div>

          <div className="ag-toolbar-actions">
            <label className="ag-steps-select" title="单次任务最多执行的 ReAct 推理轮数">
              <span>上限</span>
              <select
                value={a.maxSteps}
                disabled={running}
                onChange={(e) => a.setMaxSteps(Number(e.target.value))}
              >
                <option value={3}>3 步</option>
                <option value={5}>5 步</option>
                <option value={8}>8 步</option>
              </select>
            </label>
            <button
              type="button"
              className={`ag-ghost-btn ${a.schemaOpen ? 'active' : ''}`}
              onClick={() => a.setSchemaOpen((v) => !v)}
            >
              {a.schemaOpen ? '收起 Schema' : 'Schema 契约'}
            </button>
            <button
              type="button"
              className={`ag-ghost-btn ${a.promptOpen ? 'active' : ''}`}
              onClick={() => a.setPromptOpen((v) => !v)}
            >
              补充约束
            </button>
          </div>
        </div>

        {/* 可折叠：工具 JSON Schema 契约面板 */}
        {a.schemaOpen && (
          <div className="ag-drawer">
            <div className="ag-drawer-head">
              <strong>OpenAI Function Calling 工具注册表（安全沙箱）</strong>
              <div className="ag-drawer-btns">
                <button type="button" className="ag-mini-btn" disabled={running} onClick={a.enableAllTools}>
                  全选
                </button>
                <button type="button" className="ag-mini-btn" disabled={running} onClick={a.disableAllTools}>
                  全不选
                </button>
              </div>
            </div>
            <div className="ag-schema-grid">
              {a.tools.map((t) => (
                <div key={t.name} className="ag-schema-card">
                  <div className="ag-schema-top">
                    <span>{t.label}</span>
                    <code>{t.name}</code>
                  </div>
                  <p className="ag-schema-desc">{t.description}</p>
                  <pre className="ag-pre">{JSON.stringify(t.parameters, null, 2)}</pre>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* 可折叠：自定义补充 System Prompt */}
        {a.promptOpen && (
          <div className="ag-drawer">
            <input
              type="text"
              className="ag-sys-input"
              placeholder="可选：附加自定义输出风格或约束（如“所有数字保留两位小数，末尾附 Markdown 对比表”）…"
              value={a.systemPrompt}
              disabled={running}
              onChange={(e) => a.setSystemPrompt(e.target.value)}
            />
          </div>
        )}
      </div>

      {/* 主滚动区：预设演练 / ReAct 推理树 + 最终回答 */}
      <div className="ag-scroll">
        {isIdle ? (
          <div className="ag-empty">
            <div className="ag-hero">
              <h2>🤖 ReAct 工具调用工作台</h2>
              <p>
                可视化追踪 <code>Thought → Tool Call → Observation → Final Answer</code> 完整多步闭环。
                支持自由组合沙箱工具、审阅 JSON Schema 契约与回放历史执行轨迹。
              </p>
            </div>

            {a.presets.length > 0 && (
              <div className="ag-presets">
                {a.presets.map((p, idx) => (
                  <button
                    key={idx}
                    type="button"
                    className="ag-preset-card"
                    onClick={() => void a.runTask(p.prompt)}
                  >
                    <div className="ag-preset-title">{p.title}</div>
                    <div className="ag-preset-prompt">{p.prompt}</div>
                    <span className="ag-preset-cta">一键演练 →</span>
                  </button>
                ))}
              </div>
            )}
          </div>
        ) : (
          <div className="ag-trace-wrap">
            {/* 任务目标与实时指标横幅 */}
            <div className="ag-task-banner">
              <div className="ag-task-top">
                <span className={`ag-status-pill ${a.phase}`}>
                  {a.phase === 'running' && '🟢 正在推理'}
                  {a.phase === 'done' && '✅ 推理完成'}
                  {a.phase === 'stopped' && '⏹ 已手动中止'}
                  {a.phase === 'error' && '⚠️ 执行中断'}
                </span>
                <div className="ag-metrics">
                  <span>推理 {a.metrics ? a.metrics.stepsUsed : a.steps.length} 步</span>
                  <span>·</span>
                  <span>调用 {a.metrics ? a.metrics.toolCallsCount : totalCallsLive} 次工具</span>
                  {a.metrics && (
                    <>
                      <span>·</span>
                      <span>总耗时 {(a.metrics.totalMs / 1000).toFixed(2)} s</span>
                    </>
                  )}
                  {a.metrics?.usage?.total_tokens ? (
                    <>
                      <span>·</span>
                      <span>{a.metrics.usage.total_tokens} Tokens</span>
                    </>
                  ) : null}
                </div>
              </div>
              <div className="ag-task-text">{a.activeTask}</div>
            </div>

            {/* 推理步骤时间轴 */}
            <div className="ag-timeline">
              {a.steps.map((s) => (
                <StepNode key={s.step} step={s} toolMap={toolMap} />
              ))}
            </div>

            {/* 错误提示 */}
            {a.errorMsg && <div className="msg error ag-error">⚠️ {a.errorMsg}</div>}

            {/* 最终汇总回答 */}
            {(a.answer || (running && a.steps.some((s) => s.is_final))) && (
              <div className="ag-final-card">
                <div className="ag-final-head">
                  <span>✨ 最终结论（Final Answer）</span>
                  {a.answer && (
                    <button
                      type="button"
                      className="ag-mini-btn"
                      onClick={() =>
                        copyText(a.answer, () => {
                          setAnsCopied(true)
                          setTimeout(() => setAnsCopied(false), 1500)
                        })
                      }
                    >
                      {ansCopied ? '已复制' : '复制结论'}
                    </button>
                  )}
                </div>
                <div
                  className="msg assistant ag-final-body"
                  dangerouslySetInnerHTML={{
                    __html: renderMd(a.answer) + (running ? '<span class="cursor"></span>' : ''),
                  }}
                />
              </div>
            )}
          </div>
        )}
      </div>

      {/* 底部任务输入栏 */}
      <footer>
        <div className="input-row ag-input-row">
          <textarea
            value={a.taskInput}
            onChange={(e) => a.setTaskInput(e.target.value)}
            onKeyDown={a.onKeyDown}
            placeholder="输入需要多步推理或调用工具的任务（Ctrl + Enter 立即执行）…"
            disabled={running}
          />
          {running ? (
            <button type="button" className="ag-stop-btn" onClick={a.stopRun}>
              ⏹ 停止
            </button>
          ) : (
            <button
              type="button"
              id="send"
              disabled={!a.taskInput.trim()}
              onClick={() => void a.runTask()}
            >
              开始推理
            </button>
          )}
        </div>
      </footer>
    </div>
  )
}
