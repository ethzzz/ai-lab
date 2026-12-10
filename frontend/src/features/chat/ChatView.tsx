import { useEffect, useState } from 'react'

import type { Template } from '../../api/types'
import MessageBubble from './MessageBubble'
import ChatInput from './ChatInput'
import type { UseChatResult } from './useChat'

interface Props {
  c: UseChatResult
  hidden: boolean
  model: string
  templates: Template[]
  template: string
  onTemplateChange: (key: string) => void
}

const STARTER_PROMPTS = [
  {
    icon: '💡',
    title: '架构与代码评审',
    desc: '梳理边界条件、并发隐患与可维护性重构建议',
    prompt: '请帮我做一次代码架构评审：分析前后端分离项目中最容易踩坑的 5 个性能与状态同步问题，并给出可落地的排查清单。',
  },
  {
    icon: '🛠️',
    title: '排查线上报错',
    desc: '结合日志定位 Spring Boot / Next.js / Docker 常见故障',
    prompt: '我的 Nginx 反向代理 SSE 流式接口时前端总是等全部结束才一次性收到数据，请给我一份完整的 Nginx + 后端排查与配置清单。',
  },
  {
    icon: '✍️',
    title: '技术文档润色',
    desc: '把零散踩坑记录整理成结构清晰的技术复盘',
    prompt: '请给我一份高质量工程故障复盘（Postmortem）文档的 Markdown 模板，包含时间线、根因分析与防复发门禁。',
  },
  {
    icon: '⚡',
    title: '技术方案对比',
    desc: '多维度对比选型优缺点、成本与演进路径',
    prompt: '请用表格对比 SSE、WebSocket 与长轮询在 AI 流式对话场景下的优缺点、连接管理与 Nginx 代理注意事项。',
  },
] as const

/**
 * 聊天主视图：
 * - 空态：居中 NoteLab AI 欢迎 Hero + 4 张可点击快捷开场卡片；
 * - 对话态：居中 820px 可读流 + 悬浮「回到底部」按钮；
 * - 底部：现代悬浮圆角输入卡片（集成预设切换与停止生成）。
 */
export default function ChatView({
  c,
  hidden,
  model,
  templates,
  template,
  onTemplateChange,
}: Props) {
  const [showScrollBtn, setShowScrollBtn] = useState(false)

  useEffect(() => {
    const el = c.chatRef.current
    if (!el) return
    const onScroll = () => {
      const dist = el.scrollHeight - el.scrollTop - el.clientHeight
      setShowScrollBtn(dist > 180)
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => el.removeEventListener('scroll', onScroll)
  }, [c.chatRef])

  const scrollToBottom = () => {
    const el = c.chatRef.current
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }

  return (
    <div id="chatView" className="view" hidden={hidden}>
      <div id="chat" ref={c.chatRef}>
        {c.msgs.length === 0 ? (
          <div className="welcome-wrap" id="empty">
            <div className="welcome-hero">
              <div className="welcome-emblem" aria-hidden="true">
                AI
              </div>
              <div className="welcome-pill">
                <span className="status-dot" aria-hidden="true" />
                NoteLab Model Gateway · {model || 'ai-chat'}
              </div>
              <h1 className="welcome-title">你好，今天想探索什么？</h1>
              <p className="welcome-sub">
                多轮上下文记忆 · 流式 Markdown 代码块 · 支持在左侧批量管理与导出会话
              </p>
            </div>

            <div className="starter-grid">
              {STARTER_PROMPTS.map((item) => (
                <button
                  key={item.title}
                  type="button"
                  className="starter-card"
                  disabled={c.busy}
                  onClick={() => c.send(item.prompt)}
                >
                  <div className="starter-top">
                    <span className="starter-icon" aria-hidden="true">
                      {item.icon}
                    </span>
                    <strong className="starter-title">{item.title}</strong>
                    <span className="starter-arrow" aria-hidden="true">
                      ↗
                    </span>
                  </div>
                  <p className="starter-desc">{item.desc}</p>
                </button>
              ))}
            </div>
          </div>
        ) : (
          <div className="chat-stream">
            {c.msgs.map((m, idx) => (
              <MessageBubble
                key={m.key}
                m={m}
                model={model}
                isLast={idx === c.msgs.length - 1}
                busy={c.busy}
                onRegenerate={c.regenerate}
              />
            ))}
          </div>
        )}
      </div>

      {showScrollBtn && c.msgs.length > 0 && (
        <button
          type="button"
          className="scroll-bottom-btn"
          onClick={scrollToBottom}
          title="回到底部"
        >
          ↓ 回到底部
        </button>
      )}

      <ChatInput
        value={c.input}
        disabled={c.busy}
        templates={templates}
        template={template}
        onTemplateChange={onTemplateChange}
        onChange={c.setInput}
        onSend={() => c.send()}
        onStop={c.stop}
        inputRef={c.inputRef}
      />
    </div>
  )
}
