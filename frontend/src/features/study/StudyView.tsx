import { useEffect, useMemo, useRef } from 'react'
import type { MouseEvent } from 'react'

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
  rewrite: '改写',
  retrieve: '检索',
  rerank: '精排',
  generate: '生成',
}

function TurnAnswer({
  turn,
  turnIndex,
  isFocused,
  onFocusTurn,
  onCiteClick,
}: {
  turn: StudyTurn
  turnIndex: number
  isFocused: boolean
  onFocusTurn: () => void
  onCiteClick: (ref: number) => void
}) {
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

      {/* 执行过程步骤时间线 */}
      {turn.steps.length > 0 && (
        <div className="st-steps">
          {turn.steps.map((st) => (
            <div key={st.stage} className="st-step-item">
              <span className={`st-step-dot st-dot-${st.stage}`} />
              <span className="st-step-stage">{STAGE_LABELS[st.stage] ?? st.stage}</span>
              <span className="st-step-label">{st.label}</span>
              {st.ms !== undefined && <span className="st-step-ms">{st.ms} ms</span>}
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
            {turn.grounded === false
              ? '🛡️ 边界拒答保护'
              : '✨ 伴学讲解（点击角标查看原文证据）'}
          </span>
          {turn.metrics && (
            <span className="st-metrics">
              {turn.metrics.retrievalMode.toUpperCase()}
              {turn.metrics.rerankMode ? ` / ${turn.metrics.rerankMode.toUpperCase()}` : ''} · 首字{' '}
              {turn.metrics.ttftMs}ms · 总计 {(turn.metrics.totalMs / 1000).toFixed(1)}s
              {turn.metrics.usage?.total_tokens ? ` · ${turn.metrics.usage.total_tokens} tok` : ''}
            </span>
          )}
        </div>

        {turn.phase === 'running' && !turn.answer ? (
          <div className="st-skeleton">正在执行多路检索与精排，准备生成讲解…</div>
        ) : (
          <div
            className="st-answer-md msg msg-body"
            onClick={handleAnswerClick}
            dangerouslySetInnerHTML={{ __html: renderedAnswer }}
          />
        )}
      </div>
    </div>
  )
}

export default function StudyView({ s, hidden }: Props) {
  const running = s.phase === 'running'
  const kb = s.status?.kb
  const evalSummary = s.status?.eval_summary
  const mainColRef = useRef<HTMLDivElement | null>(null)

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
      {/* 顶部知识库状态、精排切换、评测基线与领域筛选条 */}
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

          {kb?.last_ingested_at && (
            <span className="st-meta-muted">最近同步：{kb.last_ingested_at}</span>
          )}
        </div>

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

      {/* 主内容区：左侧多轮流式问答与步骤，右侧原文证据抽屉 */}
      <div className="st-body">
        <div className="st-main-col" ref={mainColRef}>
          {s.turns.length === 0 ? (
            <div className="st-empty">
              <div className="st-empty-icon">🧭</div>
              <h2>NoteLab AI 伴学导师（M2 · 多路混合检索与多轮改写）</h2>
              <p>
                直接检索本站 <b>{kb?.docs_count ?? 546} 篇系统教材</b>，支持{' '}
                <b>多轮指代追问改写</b>、<b>Multi-RRF 融合</b> 与 <b>规则 / LLM 双精排</b>；
                超出知识库范围的问题会主动拒答，绝不硬编。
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

      {/* 底部输入栏（支持多轮上下文追问提示） */}
      <div className="st-composer-wrap">
        {s.turns.length > 0 && (
          <div className="st-followup-bar">
            <span>
              💬 多轮上下文已挂载（{s.turns.length} 轮）· 可直接追问（如「那线上排查它应该加什么参数？」），系统将自动改写指代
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
                ? '继续基于当前内容追问（Enter 发送，Shift+Enter 换行）…'
                : '输入你想学习或排查的问题（Enter 发送，Shift+Enter 换行）…'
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
