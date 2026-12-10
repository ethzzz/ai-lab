import { memo, useState } from 'react'
import type { MouseEvent } from 'react'

import { copyText } from '../../lib/copy'
import { esc, renderMd } from '../../lib/markdown'
import type { UiMessage } from './useChat'

const CURSOR = '<span class="cursor"></span>'

interface Props {
  m: UiMessage
  model?: string
  isLast?: boolean
  busy?: boolean
  onRegenerate?: () => void
}

/**
 * 现代 AI 对话消息行（参考 DeepSeek / Claude / ChatGPT，融合 NoteLab 视觉）：
 * - user：右对齐清透科技蓝气泡 + 悬停一键复制；
 * - assistant：左对齐文档级排版 + NoteLab AI 徽标头像 + 代码块复制委托 + 复制全文 / 重新生成操作条；
 * - error：警示卡片 + 一键重试。
 */
function MessageBubble({ m, model, isLast, busy, onRegenerate }: Props) {
  const [copied, setCopied] = useState(false)

  const handleCopy = () => {
    copyText(m.content, () => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1600)
    })
  }

  // 代码块右上角「复制代码」事件委托
  const handleBodyClick = (e: MouseEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement | null
    if (!target || !target.classList.contains('code-copy')) return
    const block = target.closest('.code-block')
    const code = block?.querySelector('pre code')?.textContent ?? ''
    if (!code) return
    copyText(code, () => {
      target.textContent = '✓ 已复制'
      target.classList.add('copied')
      window.setTimeout(() => {
        target.textContent = '复制代码'
        target.classList.remove('copied')
      }, 1600)
    })
  }

  if (m.role === 'user') {
    const html = esc(m.content).replace(/\n/g, '<br>')
    return (
      <div className="msg-row user">
        <div className="msg-col user">
          <div className="msg user" dangerouslySetInnerHTML={{ __html: html }} />
          <div className="msg-actions user">
            <button type="button" className="msg-act-btn" onClick={handleCopy} title="复制消息">
              {copied ? '✓ 已复制' : '复制'}
            </button>
          </div>
        </div>
      </div>
    )
  }

  let html: string
  if (m.streaming) html = renderMd(m.content) + CURSOR
  else if (m.role === 'assistant')
    html = renderMd(m.content) || '<p class="msg-empty">（空回复）</p>'
  else html = renderMd(m.content)

  const isError = m.role === 'error'

  return (
    <div className={'msg-row ' + m.role}>
      <div className={'msg-avatar ' + (isError ? 'error' : 'ai')} aria-hidden="true">
        {isError ? '!' : 'AI'}
      </div>
      <div className="msg-col assistant">
        <div className="msg-meta">
          <span className="msg-sender">{isError ? '系统提示' : 'NoteLab AI'}</span>
          {!isError && model && <span className="msg-model-tag">{model}</span>}
          {m.streaming && <span className="msg-streaming-tag">生成中…</span>}
        </div>
        <div
          className={'msg ' + m.role}
          onClick={handleBodyClick}
          dangerouslySetInnerHTML={{ __html: html }}
        />
        {!m.streaming && (
          <div className="msg-actions">
            {!isError && m.content.trim() && (
              <button type="button" className="msg-act-btn" onClick={handleCopy} title="复制 Markdown 原文">
                {copied ? '✓ 已复制' : '📋 复制'}
              </button>
            )}
            {isLast && onRegenerate && (
              <button
                type="button"
                className="msg-act-btn"
                disabled={busy}
                onClick={onRegenerate}
                title={isError ? '重试请求' : '重新生成回复'}
              >
                🔄 {isError ? '重试' : '重新生成'}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  )
}

export default memo(MessageBubble)
