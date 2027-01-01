import { useEffect, useMemo, useRef, useState } from 'react'
import type { MouseEvent } from 'react'

import type {
  StudyFlashcardDraft,
  StudyMemoryCategory,
  StudyPendingApproval,
  StudyQuizCard,
} from '../../api/types'
import { copyText } from '../../lib/copy'
import { renderMd } from '../../lib/markdown'
import type { StudyTurn, UseStudyResult } from './useStudy'

interface Props {
  s: UseStudyResult
  hidden: boolean
}

/** 把回答中的 `[1]`、`[2]` 引用角标升级成可点击按钮（受 `maxRef` 边界约束，防伪造编号）。 */
function decorateCitations(html: string, maxRef: number): string {
  if (maxRef <= 0) return html
  return html.replace(/\[(\d{1,2})\]/g, (full, numStr: string) => {
    const n = Number(numStr)
    if (!Number.isInteger(n) || n < 1 || n > maxRef) return full
    return `<button type="button" class="st-cite-pill" data-ref="${n}" title="查看来源片段 [${n}]">[${n}]</button>`
  })
}

const FEATURED_CATEGORIES = [
  'Agent全栈学习路线',
  'Java学习路线',
  'React学习路线',
  'Vue学习路线',
  'SQL学习路线',
  'AI Agent前端学习路线',
  'AI应用开发学习路线',
]

const STAGE_LABELS: Record<string, string> = {
  connect: '连接',
  guardrail: '护栏',
  chapter: '章节',
  memory: '记忆',
  rewrite: '改写',
  retrieve: '检索',
  rerank: '精排',
  context: '上下文',
  agent: '编排',
  approval: '审批',
  generate: '生成',
}

const MEMORY_CATEGORY_META: Record<string, { label: string; cls: string }> = {
  weak_point: { label: '薄弱点', cls: 'is-weak' },
  mastered: { label: '已掌握', cls: 'is-mastered' },
  preference: { label: '学习偏好', cls: 'is-pref' },
  goal: { label: '学习目标', cls: 'is-goal' },
}

function stageLabelOf(stage: string): string {
  if (STAGE_LABELS[stage]) return STAGE_LABELS[stage]
  if (stage.startsWith('agent_')) return '推理'
  if (stage.startsWith('tool_')) return '工具'
  return stage
}

function QuizCardsBlock({ quizzes }: { quizzes: StudyQuizCard[] }) {
  const [selected, setSelected] = useState<Record<number, number>>({})
  if (!quizzes.length) return null
  return (
    <div className="st-quiz-wrap" onClick={(e) => e.stopPropagation()}>
      <div className="st-quiz-head">📝 随堂自测卡（点击选项核对解析）</div>
      <div className="st-quiz-list">
        {quizzes.map((qz, qIdx) => {
          const picked = selected[qIdx]
          const answered = picked !== undefined
          const isRight = picked === qz.answer_index
          return (
            <div key={qIdx} className="st-quiz-card">
              <div className="st-quiz-q">
                {qIdx + 1}. {qz.question}
              </div>
              <div className="st-quiz-opts">
                {qz.options.map((opt, oIdx) => {
                  const letter = String.fromCharCode(65 + oIdx)
                  let cls = 'st-quiz-opt'
                  if (answered) {
                    if (oIdx === qz.answer_index) cls += ' is-correct'
                    else if (oIdx === picked) cls += ' is-wrong'
                  }
                  return (
                    <button
                      key={oIdx}
                      type="button"
                      className={cls}
                      onClick={() => setSelected((prev) => ({ ...prev, [qIdx]: oIdx }))}
                    >
                      <span className="st-quiz-letter">{letter}</span>
                      <span>{opt}</span>
                    </button>
                  )
                })}
              </div>
              {answered && (
                <div className={`st-quiz-exp ${isRight ? 'ok' : 'bad'}`}>
                  <div>
                    <b>{isRight ? '✅ 回答正确' : `❌ 正确答案：${String.fromCharCode(65 + qz.answer_index)}`}</b>
                    {' — '}
                    {qz.explanation}
                  </div>
                  {qz.source_url && (
                    <a
                      className="st-cite-link"
                      href={qz.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      来源：{qz.source_title || '查看原文'} ↗
                    </a>
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}

interface EditableCard extends StudyFlashcardDraft {
  checked: boolean
  tagsText: string
}

function ApprovalFlashcardsCard({
  approval,
  resuming,
  onSubmit,
}: {
  approval: StudyPendingApproval
  resuming: boolean
  onSubmit: (
    decision: 'approve' | 'edit_and_approve' | 'reject',
    editedCards?: StudyFlashcardDraft[],
    reason?: string,
  ) => void
}) {
  const [cards, setCards] = useState<EditableCard[]>(() =>
    (approval.items || []).map((c) => ({
      ...c,
      checked: true,
      tagsText: (c.tags || []).join(', '),
    })),
  )
  const [edited, setEdited] = useState(false)

  useEffect(() => {
    setCards(
      (approval.items || []).map((c) => ({
        ...c,
        checked: true,
        tagsText: (c.tags || []).join(', '),
      })),
    )
    setEdited(false)
  }, [approval.idempotency_key, approval.items])

  const checkedCards = cards.filter((c) => c.checked && c.title.trim())

  const updateCard = (idx: number, patch: Partial<EditableCard>) => {
    setEdited(true)
    setCards((prev) => prev.map((c, i) => (i === idx ? { ...c, ...patch } : c)))
  }

  const handleApprove = () => {
    if (!checkedCards.length || resuming) return
    const payload: StudyFlashcardDraft[] = checkedCards.map((c) => ({
      title: c.title.trim(),
      question: c.question.trim() || c.title.trim(),
      answer: c.answer.trim(),
      tags: c.tagsText
        .split(/[,，\s]+/)
        .map((t) => t.trim())
        .filter(Boolean),
      source_url: c.source_url,
    }))
    onSubmit(edited ? 'edit_and_approve' : 'approve', payload)
  }

  return (
    <div className="st-hitl-card" onClick={(e) => e.stopPropagation()}>
      <div className="st-hitl-head">
        <span>⏸️ HITL 人工审批 · 写入 NoteLab SM-2 速查卡（Checkpoint 已落盘）</span>
        <span className="st-hitl-ver">v{approval.version}</span>
      </div>
      <div className="st-hitl-desc">
        勾选并按需修改下方闪卡内容。批准后将严格执行 <b>pull → LWW + 墓碑合并 → push</b>，同步更新云端与本机{' '}
        <code>notelab.memory.v1</code>，绝不覆盖已有摘录、闪卡、片段与习惯。
      </div>
      <div className="st-hitl-list">
        {cards.map((c, idx) => (
          <div key={idx} className={`st-hitl-item ${c.checked ? '' : 'is-unchecked'}`}>
            <div className="st-hitl-row-top">
              <label className="st-hitl-check">
                <input
                  type="checkbox"
                  checked={c.checked}
                  disabled={resuming}
                  onChange={(e) => updateCard(idx, { checked: e.target.checked })}
                />
                <span>卡片 #{idx + 1}</span>
              </label>
              <input
                className="st-hitl-input st-hitl-title-input"
                value={c.title}
                disabled={resuming || !c.checked}
                placeholder="卡片标题（逻辑去重键）"
                onChange={(e) => updateCard(idx, { title: e.target.value })}
              />
            </div>
            <label className="st-hitl-field">
              <span>正面问题</span>
              <input
                className="st-hitl-input"
                value={c.question}
                disabled={resuming || !c.checked}
                onChange={(e) => updateCard(idx, { question: e.target.value })}
              />
            </label>
            <label className="st-hitl-field">
              <span>背面答案</span>
              <textarea
                className="st-hitl-textarea"
                rows={3}
                value={c.answer}
                disabled={resuming || !c.checked}
                onChange={(e) => updateCard(idx, { answer: e.target.value })}
              />
            </label>
            <label className="st-hitl-field">
              <span>标签（逗号分隔）</span>
              <input
                className="st-hitl-input"
                value={c.tagsText}
                disabled={resuming || !c.checked}
                onChange={(e) => updateCard(idx, { tagsText: e.target.value })}
              />
            </label>
          </div>
        ))}
      </div>
      <div className="st-hitl-actions">
        <button
          type="button"
          className="st-btn st-btn-approve"
          disabled={resuming || checkedCards.length === 0}
          onClick={handleApprove}
        >
          {resuming ? '正在安全合并写入…' : `✅ 批准并写入 ${checkedCards.length} 张速查卡`}
        </button>
        <button
          type="button"
          className="st-btn st-btn-reject"
          disabled={resuming}
          onClick={() => onSubmit('reject', undefined, '用户手动取消写入')}
        >
          ✕ 驳回取消
        </button>
      </div>
    </div>
  )
}

function TurnAnswer({
  turn,
  turnIndex,
  isFocused,
  onFocusTurn,
  onCiteClick,
  onResumeApproval,
}: {
  turn: StudyTurn
  turnIndex: number
  isFocused: boolean
  onFocusTurn: () => void
  onCiteClick: (ref: number) => void
  onResumeApproval: (
    decision: 'approve' | 'edit_and_approve' | 'reject',
    editedCards?: StudyFlashcardDraft[],
    reason?: string,
  ) => void
}) {
  const [stepsOpen, setStepsOpen] = useState(false)
  const showStepsList = turn.phase === 'running' || stepsOpen
  const totalStepMs = useMemo(
    () => turn.steps.reduce((acc, st) => acc + (st.ms ?? 0), 0),
    [turn.steps],
  )

  const renderedAnswer = useMemo(() => {
    if (!turn.answer) return ''
    return decorateCitations(renderMd(turn.answer), turn.hits.length)
  }, [turn.answer, turn.hits.length])

  const handleAnswerClick = (e: MouseEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement | null
    if (!target) return
    const citeBtn = target.closest<HTMLButtonElement>('.st-cite-pill')
    if (citeBtn?.dataset.ref) {
      e.stopPropagation()
      onCiteClick(Number(citeBtn.dataset.ref))
      return
    }
    const copyBtn = target.closest<HTMLButtonElement>('.code-copy')
    if (copyBtn) {
      e.stopPropagation()
      const code = copyBtn.closest('.code-block')?.querySelector('pre code')?.textContent || ''
      copyText(code, () => {
        copyBtn.textContent = '已复制'
        setTimeout(() => {
          copyBtn.textContent = '复制代码'
        }, 1500)
      })
    }
  }

  const showRewriteBadge =
    turn.rewrittenQuery && turn.rewrittenQuery.trim() !== turn.query.trim()

  const promptTokens = Number(turn.metrics?.usage?.prompt_tokens ?? 0)
  const cachedTokens = Number(
    turn.metrics?.cachedTokens ?? turn.metrics?.usage?.cached_tokens ?? 0,
  )
  const cacheHitPct =
    promptTokens > 0 && cachedTokens > 0 ? Math.min(100, Math.round((cachedTokens / promptTokens) * 100)) : 0
  const ctxStats = turn.metrics?.contextStats
  const showCtxBar = Boolean(
    cachedTokens > 0 ||
      (ctxStats &&
        ((ctxStats.memories_attached ?? 0) > 0 ||
          (ctxStats.masked_observations ?? 0) > 0 ||
          (ctxStats.compacted_blocks ?? 0) > 0 ||
          (ctxStats.tokens_after ?? 0) > 0)),
  )

  return (
    <div
      className={`st-turn ${isFocused ? 'is-focused' : ''}`}
      onClick={onFocusTurn}
    >
      {/* 用户提问卡 */}
      <div className="st-user-card">
        <div className="st-user-tag">
          <span>
            第 {turnIndex + 1} 轮{turnIndex > 0 ? ' · 上下文追问' : ''} ·{' '}
            {turn.category === 'all' ? '全部路线' : turn.category}
          </span>
          {turn.hits.length > 0 && (
            <span className="st-turn-cite-hint">
              {isFocused ? '右侧正展示本轮证据' : `点击切换查看本轮 ${turn.hits.length} 条证据`}
            </span>
          )}
        </div>
        <div className="st-user-q">{turn.query}</div>
        {showRewriteBadge && (
          <div className="st-rewrite-pill" title="已结合对话上文改写为独立检索句">
            ↪ 独立检索词：{turn.rewrittenQuery}
          </div>
        )}
      </div>

      {/* 执行过程步骤时间线（运行中实时展开，完成后支持单行折叠保持多轮整洁） */}
      {turn.steps.length > 0 && (
        <div className="st-steps" onClick={(e) => e.stopPropagation()}>
          {turn.phase !== 'running' && (
            <button
              type="button"
              className="st-steps-toggle"
              onClick={() => setStepsOpen((v) => !v)}
            >
              <span>
                ⚡ 执行轨迹 · {turn.steps.length} 步
                {totalStepMs > 0 ? ` · ${totalStepMs} ms` : ''}
                {turn.toolCalls.length > 0 ? ` · ${turn.toolCalls.length} 次工具` : ''}
              </span>
              <span className="st-steps-caret">{stepsOpen ? '收起 ▴' : '展开详情 ▾'}</span>
            </button>
          )}
          {showStepsList &&
            turn.steps.map((st, i) => (
              <div key={`${st.stage}-${i}`} className="st-step-item">
                <span className={`st-step-dot st-dot-${st.stage.split('_')[0]}`} />
                <span className="st-step-stage">{stageLabelOf(st.stage)}</span>
                <span className="st-step-label">{st.label}</span>
                {st.ms !== undefined && <span className="st-step-ms">{st.ms} ms</span>}
              </div>
            ))}
        </div>
      )}

      {/* M3 工具调用卡片 */}
      {turn.toolCalls.length > 0 && (
        <div className="st-tools-wrap" onClick={(e) => e.stopPropagation()}>
          {turn.toolCalls.map((tc) => (
            <div
              key={tc.call_id}
              className={`st-tool-card ${tc.rejected ? 'is-rejected' : tc.ok === false ? 'is-fail' : 'is-ok'}`}
            >
              <div className="st-tool-top">
                <span className="st-tool-name">🛠️ {tc.name}</span>
                {tc.risk === 'WRITE_CONFIRM' && <span className="st-tool-risk">HITL 写确认</span>}
                {tc.deduplicated && <span className="st-tool-risk">幂等去重</span>}
                {tc.ms !== undefined && <span className="st-step-ms">{tc.ms} ms</span>}
              </div>
              {tc.summary && <div className="st-tool-summary">{tc.summary}</div>}
            </div>
          ))}
        </div>
      )}

      {/* 错误提示 */}
      {turn.errorMsg && <div className="st-error">⚠️ {turn.errorMsg}</div>}

      {/* 流式回答主体 */}
      <div className="st-answer-card">
        <div className="st-answer-head">
          <span>
            {turn.phase === 'waiting_approval'
              ? '⏸️ 等待人类确认（LangGraph Checkpoint 已挂起）'
              : turn.grounded === false
                ? '🛡️ 边界拒答保护'
                : '✨ 伴学讲解（点击角标查看原文证据）'}
          </span>
          {turn.metrics && (
            <span className="st-metrics">
              {turn.metrics.retrievalMode.toUpperCase()}
              {turn.metrics.rerankMode ? ` / ${turn.metrics.rerankMode.toUpperCase()}` : ''} · 首字{' '}
              {turn.metrics.ttftMs}ms · 总计 {(turn.metrics.totalMs / 1000).toFixed(1)}s
              {turn.metrics.usage?.total_tokens ? ` · ${turn.metrics.usage.total_tokens} tok` : ''}
              {cacheHitPct > 0 ? ` · 缓存 ${cacheHitPct}%` : ''}
            </span>
          )}
        </div>

        {showCtxBar && (
          <div className="st-ctx-bar">
            {cachedTokens > 0 && (
              <span
                className="st-ctx-pill is-cache"
                title={`网关 Prompt Cache 命中 ${cachedTokens} / ${promptTokens} prompt tokens`}
              >
                ⚡ 缓存命中 {cacheHitPct > 0 ? `${cacheHitPct}%` : `${cachedTokens} tok`}
              </span>
            )}
            {(ctxStats?.memories_attached ?? 0) > 0 && (
              <span className="st-ctx-pill is-mem">
                🧠 挂载 {ctxStats?.memories_attached} 条长期记忆
              </span>
            )}
            {(ctxStats?.masked_observations ?? 0) > 0 && (
              <span className="st-ctx-pill is-gov">
                🎭 遮蔽 {ctxStats?.masked_observations} 段旧工具
              </span>
            )}
            {(ctxStats?.compacted_blocks ?? 0) > 0 && (
              <span className="st-ctx-pill is-gov">
                🗜️ 压缩 {ctxStats?.compacted_blocks} 个原子块
              </span>
            )}
            {(ctxStats?.tokens_after ?? 0) > 0 && (
              <span
                className="st-ctx-pill"
                title={
                  ctxStats?.prefix_hash
                    ? `Layer 1 静态前缀指纹：${ctxStats.prefix_hash}`
                    : '上下文窗口估算占用'
                }
              >
                📏 上下文 {ctxStats?.tokens_after}/{ctxStats?.budget_tokens ?? 12000} tok (
                {Math.round((ctxStats?.usage_ratio ?? 0) * 100)}%)
              </span>
            )}
          </div>
        )}

        {turn.phase === 'running' && !turn.answer ? (
          <div className="st-skeleton">
            <span className="st-live-dot" aria-hidden="true" />
            <span>{turn.steps[turn.steps.length - 1]?.label || '正在执行多路检索与伴学推理…'}</span>
          </div>
        ) : (
          <div
            className="st-answer-md msg msg-body"
            onClick={handleAnswerClick}
            dangerouslySetInnerHTML={{ __html: renderedAnswer }}
          />
        )}

        {turn.localSyncedCount !== null && (
          <div className="st-sync-banner">
            <span>✅ 已同步云端与本机记忆库（当前共 {turn.localSyncedCount} 条）</span>
            <a href="/tools/flashcards" target="_blank" rel="noopener noreferrer" className="st-cite-link">
              打开 NoteLab 速查卡开始复习 ↗
            </a>
          </div>
        )}
      </div>

      {/* M3 交互式随堂自测卡 */}
      {turn.quizzes.length > 0 && <QuizCardsBlock quizzes={turn.quizzes} />}

      {/* M3 可编辑 HITL 闪卡审批卡 */}
      {turn.pendingApproval && (
        <ApprovalFlashcardsCard
          approval={turn.pendingApproval}
          resuming={turn.resuming}
          onSubmit={onResumeApproval}
        />
      )}
    </div>
  )
}

export default function StudyView({ s, hidden }: Props) {
  const running = s.phase === 'running'
  const kb = s.status?.kb
  const evalSummary = s.status?.eval_summary
  const mainColRef = useRef<HTMLDivElement | null>(null)
  const [memCat, setMemCat] = useState<StudyMemoryCategory>('preference')
  const [memTopic, setMemTopic] = useState('')
  const [memContent, setMemContent] = useState('')

  const handleAddMemory = async () => {
    if (!memContent.trim() || s.memoryBusy) return
    const ok = await s.addManualMemory(memCat, memTopic, memContent, 4)
    if (ok) {
      setMemTopic('')
      setMemContent('')
    }
  }

  const categoryOptions = useMemo(() => {
    const allCats = kb?.categories ?? []
    const byName = new Map(allCats.map((c) => [c.name, c.count]))
    const picked: Array<{ name: string; count: number }> = []
    for (const name of FEATURED_CATEGORIES) {
      const cnt = byName.get(name)
      if (cnt) picked.push({ name, count: cnt })
    }
    return picked
  }, [kb])

  const activeTurnIndex = useMemo(() => {
    if (!s.activeTurn) return -1
    return s.turns.findIndex((t) => t.localId === s.activeTurn?.localId)
  }, [s.turns, s.activeTurn])

  const activeHit = useMemo(
    () => s.hits.find((h) => h.ref === s.selectedRef) ?? s.hits[0] ?? null,
    [s.hits, s.selectedRef],
  )

  useEffect(() => {
    const el = mainColRef.current
    if (!el || s.turns.length === 0) return
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }, [s.turns.length])

  const modeLabel =
    s.status?.retrieval_mode === 'hybrid'
      ? 'HYBRID (Vector+BM25+RRF)'
      : 'MULTI-RRF (FTS5+同义扩展)'

  return (
    <section className="view st-view" id="studyView" hidden={hidden}>
      {/* 顶部知识库状态、Agent/精排切换、评测基线与领域筛选条 */}
      <div className="st-toolbar">
        <div className="st-toolbar-row">
          <span className="st-kb-badge" title="知识库独立落在 study-kb.db，与用户会话库物理隔离">
            📚 NoteLab 知识库：
            {kb ? (
              <b>
                {kb.docs_count} 篇 · {kb.chunks_count} 切片
              </b>
            ) : (
              '加载中…'
            )}
          </span>
          <span
            className={`st-mode-pill ${s.status?.retrieval_mode === 'hybrid' ? 'is-hybrid' : ''}`}
            title="默认启用多路 RRF + 多轮改写；配置 STUDY_EMBED_MODEL 并执行 --embed 后自动融合稠密向量"
          >
            检索：{modeLabel}
          </span>

          {/* M3 运行模式切换：自动路由（普通答疑快流 / 工具意图自动进 LangGraph）vs 强制 Agent 模式 */}
          <div className="st-rerank-switch" role="group" aria-label="伴学引擎模式">
            <button
              type="button"
              className={`st-seg-btn ${!s.agentMode ? 'active' : ''}`}
              disabled={running}
              title="自动路由：常规提问极速流式 RAG，查进度/出测验/写闪卡自动切 LangGraph 状态图"
              onClick={() => s.setAgentMode(false)}
            >
              智能路由
            </button>
            <button
              type="button"
              className={`st-seg-btn ${s.agentMode ? 'active' : ''}`}
              disabled={running}
              title="强制进入 LangGraph Agent 循环，自主调度 4 个工具（检索/进度/测验/HITL 闪卡）"
              onClick={() => s.setAgentMode(true)}
            >
              Agent 工具
            </button>
          </div>

          {/* M2 精排模式切换 */}
          <div className="st-rerank-switch" role="group" aria-label="精排策略">
            <button
              type="button"
              className={`st-seg-btn ${s.rerankMode === 'heuristic' ? 'active' : ''}`}
              disabled={running}
              title="0ms 离线多特征精排（标题/章节/标识符加权）"
              onClick={() => s.setRerankMode('heuristic')}
            >
              规则精排
            </button>
            <button
              type="button"
              className={`st-seg-btn ${s.rerankMode === 'llm' ? 'active' : ''}`}
              disabled={running}
              title={`调用快模型 ${s.status?.fast_model || 'glm-4.7-flash'} 对 Top 10 做 Listwise 语义精排`}
              onClick={() => s.setRerankMode('llm')}
            >
              LLM 精排
            </button>
          </div>

          <button
            type="button"
            className={`st-eval-btn ${s.evalOpen ? 'active' : ''}`}
            onClick={() => void s.toggleEvalPanel()}
            title="查看 30 题黄金评测集多配置量化对比（Recall@5 / MRR / 拒答率）"
          >
            📊 评测基线
            {evalSummary?.best_recall_at_5 != null
              ? ` · R@5 ${(evalSummary.best_recall_at_5 * 100).toFixed(0)}%`
              : ''}
          </button>

          <button
            type="button"
            className={`st-eval-btn st-mem-btn ${s.memoryOpen ? 'active' : ''}`}
            onClick={() => void s.toggleMemoryPanel()}
            title="管理个人长期记忆（薄弱点 / 已掌握 / 讲解偏好 / 学习目标），支持软覆盖审计与一键遗忘"
          >
            🧠 长期记忆
            <span className="st-mem-count-pill">{s.memoryCounts.active}</span>
          </button>

          <button
            type="button"
            className={`st-eval-btn ${s.diagOpen ? 'active' : ''}`}
            onClick={() => void s.toggleDiagPanel()}
            title="查看最近 Run 的分步耗时、Token 与缓存命中率、折算成本、Trajectory 评测与 5 项红蓝安全防线"
          >
            🩺 诊断与安全
          </button>

          {kb?.last_ingested_at && (
            <span className="st-meta-muted">最近同步：{kb.last_ingested_at}</span>
          )}
        </div>

        {/* 可折叠 M6 诊断、Trace 成本与红蓝安全看板 */}
        {s.diagOpen && (
          <div className="st-diag-panel">
            <div className="st-eval-head">
              <span>🩺 Haolo Space 伴学全链路诊断、成本与红蓝安全看板（只读 · 按个人账号隔离）</span>
              <div className="st-mem-head-actions">
                <button
                  type="button"
                  className="st-eval-close"
                  disabled={s.diagLoading}
                  onClick={() => void s.refreshDiagnostics()}
                >
                  {s.diagLoading ? '刷新中…' : '刷新'}
                </button>
                <button
                  type="button"
                  className="st-eval-close"
                  onClick={() => void s.toggleDiagPanel()}
                >
                  收起
                </button>
              </div>
            </div>

            {s.diagError && <div className="st-mem-err">⚠️ {s.diagError}</div>}

            {s.diagLoading && !s.diagData ? (
              <div className="st-eval-empty">正在聚合最近 Run Trace、估算成本与红蓝安全指标…</div>
            ) : s.diagData ? (
              <div className="st-diag-scroll">
                <div className="st-diag-kpis">
                  <div className="st-diag-kpi">
                    <span className="st-diag-kpi-label">最近运行 / 接地率</span>
                    <strong className="st-diag-kpi-val">
                      {s.diagData.summary.total_runs} 次 ·{' '}
                      {(s.diagData.summary.grounded_rate * 100).toFixed(0)}%
                    </strong>
                    <span className="st-diag-kpi-sub">
                      护栏拦截 {s.diagData.summary.guardrail_blocks} · 清理越界角标{' '}
                      {s.diagData.summary.invalid_citations_removed}
                    </span>
                  </div>
                  <div className="st-diag-kpi">
                    <span className="st-diag-kpi-label">首字延迟 TTFT / 总耗时</span>
                    <strong className="st-diag-kpi-val">
                      {s.diagData.summary.avg_ttft_ms.toFixed(0)} ms
                    </strong>
                    <span className="st-diag-kpi-sub">
                      P95 {s.diagData.summary.p95_ttft_ms}ms · 均值{' '}
                      {(s.diagData.summary.avg_total_ms / 1000).toFixed(1)}s
                    </span>
                  </div>
                  <div className="st-diag-kpi">
                    <span className="st-diag-kpi-label">KV Cache 命中 / 估算费用</span>
                    <strong className="st-diag-kpi-val">
                      {(s.diagData.summary.overall_cache_hit_rate * 100).toFixed(1)}% · ¥
                      {s.diagData.summary.est_total_cost_cny.toFixed(4)}
                    </strong>
                    <span className="st-diag-kpi-sub">
                      累计 {s.diagData.summary.total_tokens} tok · 缓存已省 ¥
                      {s.diagData.summary.est_cache_savings_cny.toFixed(4)}
                    </span>
                  </div>
                  <div className="st-diag-kpi">
                    <span className="st-diag-kpi-label">今日剩余额度</span>
                    <strong className="st-diag-kpi-val">
                      {s.diagData.quota?.remaining?.userRequests != null
                        ? `${s.diagData.quota.remaining.userRequests} 次`
                        : '不限'}
                    </strong>
                    <span className="st-diag-kpi-sub">
                      剩余 Token{' '}
                      {s.diagData.quota?.remaining?.userTokens != null
                        ? s.diagData.quota.remaining.userTokens.toLocaleString()
                        : '不限'}
                    </span>
                  </div>
                </div>

                {s.diagData.m6_eval && (
                  <div className="st-diag-m6-row">
                    <div className="st-diag-box">
                      <div className="st-diag-box-head">
                        <span>🎯 M6 Trajectory 轨迹稳定性</span>
                        <span className="st-diag-tag">
                          pass^{s.diagData.m6_eval.trajectory.trials_k ?? 3}{' '}
                          {((s.diagData.m6_eval.trajectory.pass_power_k ?? 0) * 100).toFixed(0)}%
                        </span>
                      </div>
                      <div className="st-diag-traj-grid">
                        <span>
                          Tool F1:{' '}
                          <b>{((s.diagData.m6_eval.trajectory.tool_f1 ?? 0) * 100).toFixed(0)}%</b>
                        </span>
                        <span>
                          保序断言:{' '}
                          <b>
                            {((s.diagData.m6_eval.trajectory.order_match_rate ?? 0) * 100).toFixed(0)}%
                          </b>
                        </span>
                        <span>
                          引用忠实度:{' '}
                          <b>
                            {((s.diagData.m6_eval.trajectory.faithfulness_rate ?? 0) * 100).toFixed(0)}%
                          </b>
                        </span>
                        <span>
                          基准集: <b>{s.diagData.m6_eval.trajectory.total_cases ?? 0} 题</b>
                        </span>
                      </div>
                    </div>

                    <div className="st-diag-box">
                      <div className="st-diag-box-head">
                        <span>🛡️ 5 项红蓝对抗安全防线</span>
                        <span className="st-diag-tag is-ok">
                          {s.diagData.m6_eval.redteam.blocked_count ?? 0}/
                          {s.diagData.m6_eval.redteam.total_vectors ?? 5} 全拦截
                        </span>
                      </div>
                      <div className="st-diag-rt-pills">
                        {(s.diagData.m6_eval.redteam.checks || []).map((c) => (
                          <span
                            key={c.id}
                            className={`st-diag-rt-pill ${c.blocked ? 'is-pass' : 'is-fail'}`}
                            title={c.defense}
                          >
                            {c.blocked ? '✓' : '✕'} {c.name}
                          </span>
                        ))}
                      </div>
                    </div>
                  </div>
                )}

                {s.diagData.runs.length > 0 ? (
                  <div className="st-eval-table-wrap">
                    <table className="st-eval-table st-diag-table">
                      <thead>
                        <tr>
                          <th>最近提问 Trace</th>
                          <th>状态</th>
                          <th>检索 / 工具 / 生成</th>
                          <th>TTFT</th>
                          <th>总耗时</th>
                          <th>Token / 缓存</th>
                          <th>估算费用</th>
                        </tr>
                      </thead>
                      <tbody>
                        {s.diagData.runs.slice(0, 12).map((r) => (
                          <tr key={r.id}>
                            <td className="st-diag-q" title={r.query}>
                              {r.query}
                            </td>
                            <td>
                              <span className={`st-diag-status is-${r.status}`}>
                                {r.status === 'blocked'
                                  ? '护栏拦截'
                                  : r.status === 'waiting_approval'
                                    ? '待审批'
                                    : r.grounded
                                      ? '正常'
                                      : '拒答'}
                              </span>
                            </td>
                            <td>
                              {r.timings.retrieve_ms} / {r.timings.tool_ms} / {r.timings.generate_ms}ms
                            </td>
                            <td>{r.ttft_ms}ms</td>
                            <td>{(r.total_ms / 1000).toFixed(1)}s</td>
                            <td>
                              {r.total_tokens}
                              {r.cache_hit_rate > 0 ? ` (${Math.round(r.cache_hit_rate * 100)}%)` : ''}
                            </td>
                            <td>¥{r.est_cost_cny.toFixed(4)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <div className="st-eval-empty">暂无运行 Trace 记录，发起一次伴学提问后即可在此查看全链路分步耗时与成本。</div>
                )}
              </div>
            ) : null}
          </div>
        )}

        {/* 可折叠 M4 学习者长期记忆管理抽屉 */}
        {s.memoryOpen && (
          <div className="st-mem-panel">
            <div className="st-mem-head">
              <div className="st-mem-head-left">
                <span>🧠 Haolo Space 学习者长期记忆</span>
                <span className="st-mem-stat-pill">
                  活跃 {s.memoryCounts.active} 条 · 历史已覆盖 {s.memoryCounts.superseded} 条
                </span>
              </div>
              <div className="st-mem-head-actions">
                <label className="st-mem-toggle">
                  <input
                    type="checkbox"
                    checked={s.showSuperseded}
                    disabled={s.memoryLoading}
                    onChange={(e) => void s.setShowSuperseded(e.target.checked)}
                  />
                  <span>显示已覆盖历史</span>
                </label>
                <button
                  type="button"
                  className="st-eval-close"
                  disabled={s.memoryLoading}
                  onClick={() => void s.refreshMemories()}
                >
                  刷新
                </button>
                <button
                  type="button"
                  className="st-eval-close"
                  onClick={() => void s.toggleMemoryPanel()}
                >
                  收起
                </button>
              </div>
            </div>

            <div className="st-mem-form">
              <select
                className="st-mem-select"
                aria-label="记忆分类"
                value={memCat}
                disabled={s.memoryBusy}
                onChange={(e) => setMemCat(e.target.value as StudyMemoryCategory)}
              >
                <option value="preference">学习偏好</option>
                <option value="weak_point">薄弱点</option>
                <option value="mastered">已掌握</option>
                <option value="goal">学习目标</option>
              </select>
              <input
                className="st-mem-input st-mem-topic"
                placeholder="主题词（如 AQS / Netty / 讲解风格）"
                value={memTopic}
                disabled={s.memoryBusy}
                onChange={(e) => setMemTopic(e.target.value)}
              />
              <input
                className="st-mem-input st-mem-content"
                placeholder="手动补充长期记忆（同主题状态更新会自动软覆盖旧记录）…"
                value={memContent}
                disabled={s.memoryBusy}
                onChange={(e) => setMemContent(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                    e.preventDefault()
                    void handleAddMemory()
                  }
                }}
              />
              <button
                type="button"
                className="st-mem-add-btn"
                disabled={s.memoryBusy || !memContent.trim()}
                onClick={() => void handleAddMemory()}
              >
                {s.memoryBusy ? '保存中…' : '+ 记住'}
              </button>
            </div>

            {s.memoryError && <div className="st-mem-err">⚠️ {s.memoryError}</div>}

            {s.memoryLoading && s.memories.length === 0 ? (
              <div className="st-eval-empty">正在读取你的长期记忆档案…</div>
            ) : s.memories.length === 0 ? (
              <div className="st-eval-empty">
                当前还没有记录长期记忆。你在 Haolo Space 伴学问答中提到自己的薄弱点（如「我对 AQS 队列还不熟」）、已掌握进度或偏好的讲解风格时，系统会在回答结束后后台自动沉淀，也可以直接在上方手动添加。
              </div>
            ) : (
              <div className="st-mem-list">
                {s.memories.map((item) => {
                  const meta = MEMORY_CATEGORY_META[item.category] ?? {
                    label: item.category,
                    cls: 'is-weak',
                  }
                  const isSuperseded = Boolean(item.superseded_at)
                  return (
                    <div
                      key={item.memory_id}
                      className={`st-mem-card ${isSuperseded ? 'is-superseded' : ''}`}
                    >
                      <div className="st-mem-card-top">
                        <span className={`st-mem-cat ${meta.cls}`}>{meta.label}</span>
                        {item.topic && <span className="st-mem-topic-tag">{item.topic}</span>}
                        <span className="st-mem-imp" title="重要度 1-5">
                          P{item.importance}
                        </span>
                        {isSuperseded ? (
                          <span className="st-mem-sup-badge">
                            {item.superseded_by === 'user_forgot' ? '已遗忘' : '已由新记忆覆盖'}
                          </span>
                        ) : (
                          <button
                            type="button"
                            className="st-mem-forget"
                            disabled={s.memoryBusy}
                            onClick={() => void s.forgetMemory(item.memory_id)}
                          >
                            遗忘
                          </button>
                        )}
                      </div>
                      <div className="st-mem-card-body">{item.content}</div>
                      <div className="st-mem-card-meta">
                        <span>生效：{item.valid_from}</span>
                        {isSuperseded && <span>失效：{item.superseded_at}</span>}
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        )}

        {/* 可折叠 M2 黄金评测量化对比抽屉 */}
        {s.evalOpen && (
          <div className="st-eval-panel">
            <div className="st-eval-head">
              <span>
                🎯 M2 黄金评测基线
                {s.evalReport
                  ? `（${s.evalReport.dataset_version} · ${s.evalReport.config.kb_docs ?? '-'} 篇 · ${s.evalReport.created_at}）`
                  : ''}
              </span>
              <button
                type="button"
                className="st-eval-close"
                onClick={() => void s.toggleEvalPanel()}
              >
                收起
              </button>
            </div>
            {s.evalLoading ? (
              <div className="st-eval-empty">正在加载最新评测对比数据…</div>
            ) : !s.evalReport || !s.evalReport.configs.length ? (
              <div className="st-eval-empty">
                尚未写入评测基线，可在服务端运行 <code>python -m app.study.eval_rag --save</code>{' '}
                生成 30 题量化对比。
              </div>
            ) : (
              <div className="st-eval-table-wrap">
                <table className="st-eval-table">
                  <thead>
                    <tr>
                      <th>检索与精排配置</th>
                      <th>Recall@1</th>
                      <th>Recall@5</th>
                      <th>MRR</th>
                      <th>多轮 R@5</th>
                      <th>库外拒答</th>
                      <th>误拒率</th>
                      <th>平均耗时</th>
                    </tr>
                  </thead>
                  <tbody>
                    {s.evalReport.configs.map((row) => {
                      const m = row.metrics
                      const mt = m.by_bucket?.multi_turn?.recall_at_5 ?? 0
                      return (
                        <tr key={row.key}>
                          <td>{row.label}</td>
                          <td>{(m.recall_at_1 * 100).toFixed(1)}%</td>
                          <td>
                            <b>{(m.recall_at_5 * 100).toFixed(1)}%</b>
                          </td>
                          <td>{m.mrr.toFixed(4)}</td>
                          <td>{(mt * 100).toFixed(1)}%</td>
                          <td>{(m.refusal_rate * 100).toFixed(1)}%</td>
                          <td>{(m.false_refusal_rate * 100).toFixed(1)}%</td>
                          <td>{m.avg_ms.toFixed(0)}ms</td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}

        <div className="st-toolbar-row st-cat-row">
          <span className="st-label">知识领域</span>
          <div className="st-cat-chips">
            <button
              type="button"
              className={`st-chip ${s.category === 'all' ? 'active' : ''}`}
              disabled={running}
              onClick={() => s.setCategory('all')}
            >
              全部路线
            </button>
            {categoryOptions.map((cat) => (
              <button
                key={cat.name}
                type="button"
                className={`st-chip ${s.category === cat.name ? 'active' : ''}`}
                disabled={running}
                onClick={() => s.setCategory(cat.name)}
              >
                {cat.name.replace(/学习路线$/, '')} ({cat.count})
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* 主内容区：左侧多轮问答/工具/审批，右侧原文证据抽屉 */}
      <div className="st-body">
        <div className="st-main-col" ref={mainColRef}>
          {s.turns.length === 0 ? (
            <div className="st-empty">
              <div className="st-empty-icon">🧭</div>
              <h2>Haolo Space AI 伴学导师（M6 · 完整生产闭环）</h2>
              <p>
                基于 <b>{kb?.docs_count ?? 576} 篇博客教材</b>、<b>LangGraph 状态图</b>、<b>长期记忆引擎</b> 与 <b>纵深安全护栏</b>：支持多会话切换导出、学习中心章节联动、KV Cache 缓存与 Trace 成本诊断、随堂测验及 <b>HITL 人工审批写速查卡</b>。
              </p>
              <div className="st-presets">
                {(s.status?.presets ?? []).map((p) => (
                  <button
                    key={p.title}
                    type="button"
                    className="st-preset-card"
                    onClick={() => void s.runQuery(p.query, p.category, true)}
                  >
                    <div className="st-preset-head">
                      <span className="st-preset-title">{p.title}</span>
                      <span className="st-preset-cat">
                        {p.category === 'all' ? '全站' : p.category.replace(/学习路线$/, '')}
                      </span>
                    </div>
                    <div className="st-preset-q">{p.query}</div>
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="st-thread">
              {s.turns.map((turn, idx) => (
                <TurnAnswer
                  key={turn.localId}
                  turn={turn}
                  turnIndex={idx}
                  isFocused={s.activeTurn?.localId === turn.localId}
                  onFocusTurn={() => s.selectTurn(turn.localId)}
                  onCiteClick={(ref) => s.selectTurn(turn.localId, ref)}
                  onResumeApproval={(decision, cards, reason) =>
                    void s.resumeApproval(turn.localId, decision, cards, reason)
                  }
                />
              ))}
            </div>
          )}
        </div>

        {/* 右侧：可溯源证据抽屉（自动跟随当前选中轮次） */}
        <aside className="st-cite-col" aria-label="原文引用证据">
          <div className="st-cite-head">
            <span>
              📎 原文引用证据
              {activeTurnIndex >= 0 ? ` · 第 ${activeTurnIndex + 1} 轮` : ''} ({s.hits.length})
            </span>
            {s.grounded === false && <span className="st-ungrounded-tag">低置信度</span>}
          </div>

          {s.hits.length === 0 ? (
            <div className="st-cite-empty">
              提问后，这里会展示当前轮次召回命中的博客切片、通道来源与原文直达链接；多轮追问时可点击任意轮次切换证据。
            </div>
          ) : (
            <div className="st-cite-list">
              {s.hits.map((hit) => {
                const isActive = activeHit?.ref === hit.ref
                return (
                  <div
                    key={hit.chunk_id}
                    className={`st-cite-card ${isActive ? 'is-active' : ''}`}
                    onClick={() => s.setSelectedRef(hit.ref)}
                  >
                    <div className="st-cite-top">
                      <span className="st-cite-num">[{hit.ref}]</span>
                      <span className="st-cite-cat">{hit.category}</span>
                      <span className="st-cite-score" title={`通道：${hit.channel}`}>
                        {hit.channel.toUpperCase()} · {hit.score}
                      </span>
                    </div>
                    <div className="st-cite-title">{hit.title}</div>
                    <div className="st-cite-path">{hit.heading_path}</div>
                    <p className="st-cite-snippet">{hit.snippet}</p>
                    <a
                      className="st-cite-link"
                      href={hit.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      onClick={(e) => e.stopPropagation()}
                    >
                      打开博客原文章节 ↗
                    </a>
                  </div>
                )
              })}
            </div>
          )}
        </aside>
      </div>

      {/* 底部输入栏（支持学习中心联动章节条与多轮上下文追问提示） */}
      <div className="st-composer-wrap">
        {s.chapterContext?.chapter_title && (
          <div className="st-chapter-banner">
            <div className="st-chapter-main">
              <span className="st-chapter-pill">📖 已联动学习中心</span>
              {s.chapterContext.module_title && (
                <span className="st-chapter-mod">{s.chapterContext.module_title}</span>
              )}
              <strong className="st-chapter-title" title={s.chapterContext.chapter_title}>
                《{s.chapterContext.chapter_title}》
              </strong>
              {s.chapterContext.article_url && (
                <a
                  href={s.chapterContext.article_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="st-cite-link"
                >
                  原文 ↗
                </a>
              )}
              <a href="/learn" className="st-chapter-back">
                返回学习中心 ↗
              </a>
            </div>
            <div className="st-chapter-actions">
              <button
                type="button"
                className="st-chapter-quick"
                disabled={running}
                onClick={() =>
                  void s.runQuery(
                    `请结合《${s.chapterContext?.chapter_title}》的核心机制，用通俗对比帮我讲透重点和常见踩坑。`,
                  )
                }
              >
                💡 讲透本节
              </button>
              <button
                type="button"
                className="st-chapter-quick"
                disabled={running}
                onClick={() =>
                  void s.runQuery(
                    `围绕《${s.chapterContext?.chapter_title}》出 3 道随堂单选题考考我。`,
                  )
                }
              >
                📝 随堂 3 题
              </button>
              <button
                type="button"
                className="st-chapter-quick"
                disabled={running}
                onClick={() =>
                  void s.runQuery(
                    `把《${s.chapterContext?.chapter_title}》最值得记忆的要点提炼成 2 张速查卡，待我确认后写入速查卡库。`,
                  )
                }
              >
                🃏 提炼速查卡
              </button>
              <button
                type="button"
                className="st-chapter-close"
                disabled={running}
                title="解除当前章节上下文联动"
                onClick={s.clearChapterContext}
              >
                ✕
              </button>
            </div>
          </div>
        )}
        {s.turns.length > 0 && (
          <div className="st-followup-bar">
            <span>
              💬 多轮上下文已挂载（{s.turns.length} 轮）· 可追问细节，或直接说「把刚才的重点生成 2 张速查卡」触发 HITL 审批
            </span>
            <button
              type="button"
              className="st-followup-clear"
              disabled={running}
              onClick={s.onNew}
            >
              开启新话题
            </button>
          </div>
        )}
        <div className="st-composer">
          <textarea
            className="st-input"
            rows={2}
            placeholder={
              s.turns.length > 0
                ? '继续追问、出随堂测验，或说「把上面重点存成速查卡」（Enter 发送）…'
                : '输入技术问题，或试试「查我学习进度」「出 3 道 RAG 随堂题」「生成虚拟线程速查卡」…'
            }
            value={s.queryInput}
            onChange={(e) => s.setQueryInput(e.target.value)}
            onKeyDown={s.onKeyDown}
            disabled={running}
          />
          <div className="st-composer-actions">
            {running ? (
              <button type="button" className="st-btn st-btn-stop" onClick={s.stopRun}>
                ■ 停止
              </button>
            ) : (
              <button
                type="button"
                className="st-btn st-btn-send"
                disabled={!s.queryInput.trim()}
                onClick={() => void s.runQuery()}
              >
                {s.turns.length > 0 ? '追问 →' : '提问伴学 →'}
              </button>
            )}
          </div>
        </div>
      </div>
    </section>
  )
}
