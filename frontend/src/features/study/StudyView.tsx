import { useMemo } from 'react'
import type { MouseEvent } from 'react'

import { copyText } from '../../lib/copy'
import { renderMd } from '../../lib/markdown'
import type { UseStudyResult } from './useStudy'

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

export default function StudyView({ s, hidden }: Props) {
  const running = s.phase === 'running'
  const kb = s.status?.kb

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

  const renderedAnswer = useMemo(() => {
    if (!s.answer) return ''
    const mdHtml = renderMd(s.answer)
    return decorateCitations(mdHtml, s.hits.length)
  }, [s.answer, s.hits.length])

  const activeHit = useMemo(
    () => s.hits.find((h) => h.ref === s.selectedRef) ?? s.hits[0] ?? null,
    [s.hits, s.selectedRef],
  )

  const handleAnswerClick = (e: MouseEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement | null
    if (!target) return
    const citeBtn = target.closest<HTMLButtonElement>('.st-cite-pill')
    if (citeBtn?.dataset.ref) {
      s.setSelectedRef(Number(citeBtn.dataset.ref))
      return
    }
    const copyBtn = target.closest<HTMLButtonElement>('.code-copy')
    if (copyBtn) {
      const code = copyBtn.closest('.code-block')?.querySelector('pre code')?.textContent || ''
      copyText(code, () => {
        copyBtn.textContent = '已复制'
        setTimeout(() => {
          copyBtn.textContent = '复制代码'
        }, 1500)
      })
    }
  }

  return (
    <section className="view st-view" id="studyView" hidden={hidden}>
      {/* 顶部知识库状态与领域筛选条 */}
      <div className="st-toolbar">
        <div className="st-toolbar-row">
          <span className="st-kb-badge" title="知识库独立落在 study-kb.db，与用户会话库物理隔离">
            📚 Haolo Space 知识库：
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
            title="未授权 Embedding 时自动以 FTS5 BM25 跑通，配置 STUDY_EMBED_MODEL 后自动切混合检索"
          >
            检索模式：{s.status?.retrieval_mode === 'hybrid' ? 'HYBRID (Vector+BM25)' : 'BM25 (FTS5)'}
          </span>
          {kb?.last_ingested_at && (
            <span className="st-meta-muted">最近同步：{kb.last_ingested_at}</span>
          )}
        </div>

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

      {/* 主内容区：左侧流式问答与步骤，右侧原文证据抽屉 */}
      <div className="st-body">
        <div className="st-main-col">
          {s.phase === 'idle' && !s.activeQuery ? (
            <div className="st-empty">
              <div className="st-empty-icon">🧭</div>
              <h2>Haolo AI 伴学导师（M1 · 生产级 RAG 闭环）</h2>
              <p>
                直接检索你博客里的 <b>543 篇系统教材</b>，基于父子块原文作答并附带可点击来源引用
                <code>[1]</code>；超出知识库范围的问题会主动拒答，绝不硬编。
              </p>
              <div className="st-presets">
                {(s.status?.presets ?? []).map((p) => (
                  <button
                    key={p.title}
                    type="button"
                    className="st-preset-card"
                    onClick={() => void s.runQuery(p.query, p.category)}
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
              {/* 用户提问卡 */}
              <div className="st-user-card">
                <div className="st-user-tag">
                  提问 · {s.category === 'all' ? '全部路线' : s.category}
                </div>
                <div className="st-user-q">{s.activeQuery}</div>
              </div>

              {/* 执行过程步骤时间线 */}
              {s.steps.length > 0 && (
                <div className="st-steps">
                  {s.steps.map((st) => (
                    <div key={st.stage} className="st-step-item">
                      <span className="st-step-dot" />
                      <span className="st-step-stage">{st.stage === 'retrieve' ? '检索' : '生成'}</span>
                      <span className="st-step-label">{st.label}</span>
                      {st.ms !== undefined && <span className="st-step-ms">{st.ms} ms</span>}
                    </div>
                  ))}
                </div>
              )}

              {/* 错误提示 */}
              {s.errorMsg && <div className="st-error">⚠️ {s.errorMsg}</div>}

              {/* 流式回答主体 */}
              <div className="st-answer-card">
                <div className="st-answer-head">
                  <span>
                    {s.grounded === false ? '🛡️ 边界拒答保护' : '✨ 伴学讲解（点击角标查看原文证据）'}
                  </span>
                  {s.metrics && (
                    <span className="st-metrics">
                      {s.metrics.retrievalMode.toUpperCase()} · 首字 {s.metrics.ttftMs}ms · 总计{' '}
                      {(s.metrics.totalMs / 1000).toFixed(1)}s
                      {s.metrics.usage?.total_tokens ? ` · ${s.metrics.usage.total_tokens} tok` : ''}
                    </span>
                  )}
                </div>

                {running && !s.answer ? (
                  <div className="st-skeleton">正在检索原文并流式生成讲解…</div>
                ) : (
                  <div
                    className="st-answer-md msg msg-body"
                    onClick={handleAnswerClick}
                    dangerouslySetInnerHTML={{ __html: renderedAnswer }}
                  />
                )}
              </div>
            </div>
          )}
        </div>

        {/* 右侧：可溯源证据抽屉 */}
        <aside className="st-cite-col" aria-label="原文引用证据">
          <div className="st-cite-head">
            <span>📎 原文引用证据 ({s.hits.length})</span>
            {s.grounded === false && <span className="st-ungrounded-tag">低置信度</span>}
          </div>

          {s.hits.length === 0 ? (
            <div className="st-cite-empty">
              提问后，这里会展示本次召回命中的博客切片、相关性评分与原文直达链接。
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

      {/* 底部输入栏 */}
      <div className="st-composer">
        <textarea
          className="st-input"
          rows={2}
          placeholder="输入你想学习或排查的问题（Enter 发送，Shift+Enter 换行）…"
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
              提问伴学 →
            </button>
          )}
        </div>
      </div>
    </section>
  )
}
