import type { KeyboardEvent, RefObject } from 'react'

import type { Template } from '../../api/types'

interface Props {
  value: string
  disabled: boolean
  templates: Template[]
  template: string
  onTemplateChange: (key: string) => void
  onChange: (v: string) => void
  onSend: () => void
  onStop: () => void
  inputRef: RefObject<HTMLTextAreaElement | null>
}

/**
 * 悬浮圆角输入卡片（参考 DeepSeek / Claude / ChatGPT）：
 * - 上方自适应多行输入框（44px → 最多 180px）；
 * - 底部内置角色预设快速切换 chips + 字数提示 + 发送 / 停止生成按钮。
 */
export default function ChatInput({
  value,
  disabled,
  templates,
  template,
  onTemplateChange,
  onChange,
  onSend,
  onStop,
  inputRef,
}: Props) {
  const autoGrow = (): void => {
    const el = inputRef.current
    if (!el) return
    el.style.height = '44px'
    el.style.height = Math.min(el.scrollHeight, 180) + 'px'
  }

  const canSend = !disabled && value.trim().length > 0

  return (
    <footer className="chat-composer-wrap">
      <div className="composer-card">
        <textarea
          id="input"
          ref={inputRef}
          placeholder="给 NoteLab AI 发消息…（Enter 发送，Shift+Enter 换行）"
          rows={1}
          value={value}
          onChange={(e) => {
            onChange(e.target.value)
            autoGrow()
          }}
          onKeyDown={(e: KeyboardEvent<HTMLTextAreaElement>) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              if (canSend) onSend()
            }
          }}
        />
        <div className="composer-bar">
          <div className="composer-presets" role="group" aria-label="系统角色预设">
            {templates.map((t) => (
              <button
                key={t.key}
                type="button"
                className={'preset-chip' + (template === t.key ? ' active' : '')}
                disabled={disabled}
                onClick={() => onTemplateChange(t.key)}
              >
                {t.label}
              </button>
            ))}
          </div>
          <div className="composer-right">
            {value.length > 0 && <span className="composer-chars">{value.length} 字</span>}
            {disabled ? (
              <button
                id="send"
                type="button"
                className="send-btn stop"
                onClick={onStop}
                title="停止生成"
              >
                <span className="stop-square" aria-hidden="true" />
                停止
              </button>
            ) : (
              <button
                id="send"
                type="button"
                className="send-btn"
                onClick={() => onSend()}
                disabled={!canSend}
                title="发送消息 (Enter)"
              >
                发送 ↑
              </button>
            )}
          </div>
        </div>
      </div>
      <p className="composer-footnote">由 NoteLab Model Gateway 统一调度 · AI 回复仅供参考，重要结论请核验</p>
    </footer>
  )
}
