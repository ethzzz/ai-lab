import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import type { Template, ViewKey } from '../api/types'
import { ROUTES } from '../routes'

interface Props {
  view: ViewKey
  model: string
  templates: Template[]
  template: string
  onTemplateChange: (key: string) => void
  onToggleSidebar?: () => void
}

const THEME_KEY = 'notelab_c_theme'

/**
 * 顶栏（NoteLab 磨砂玻璃科技顶栏）：
 * - 窄屏侧栏抽屉开关 + 原生 <a href="/"> 返回主页（AGENTS.md 约定 #4）
 * - NoteLab AI 品牌标识 + 分段式视图切换 tabs
 * - Model Gateway 实时路由徽标 + 浅/深色主题切换（与 NoteLab 主站共用 notelab_c_theme）
 */
export default function Header({ view, model, onToggleSidebar }: Props) {
  const [theme, setTheme] = useState<'dark' | 'light'>(() => {
    if (typeof document === 'undefined') return 'dark'
    return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'
  })

  useEffect(() => {
    document.documentElement.dataset.theme = theme
    document.documentElement.style.colorScheme = theme
    try {
      localStorage.setItem(THEME_KEY, theme)
    } catch {
      /* ignore */
    }
  }, [theme])

  return (
    <header className="nl-header">
      <div className="hdr-left">
        {onToggleSidebar && (
          <button
            type="button"
            className="hdr-menu-btn"
            onClick={onToggleSidebar}
            aria-label="展开或收起会话侧栏"
            title="会话侧栏"
          >
            ☰
          </button>
        )}
        <a className="home-btn" href="/" title="返回 Haolo Space 主页">
          ← 主页
        </a>
        <div className="hdr-brand">
          <span className="hdr-mark" aria-hidden="true">
            H
          </span>
          <span className="title">AI Lab</span>
        </div>
      </div>

      <nav className="tabs" aria-label="AI Lab 工具切换">
        {ROUTES.map((t) => (
          <Link
            key={t.view}
            className={'tab' + (view === t.view ? ' active' : '')}
            data-view={t.view}
            to={t.path}
          >
            {t.label}
          </Link>
        ))}
      </nav>

      <div className="hdr-right">
        <span className="model-badge" id="modelName" title="当前 Model Gateway 路由别名">
          <span className="status-dot" aria-hidden="true" />
          {model || '…'}
        </span>
        <button
          type="button"
          className="theme-btn"
          onClick={() => setTheme((prev) => (prev === 'dark' ? 'light' : 'dark'))}
          title={theme === 'dark' ? '切换浅色主题' : '切换深色主题'}
          aria-label={theme === 'dark' ? '切换浅色主题' : '切换深色主题'}
        >
          {theme === 'dark' ? '☀' : '☾'}
        </button>
      </div>
    </header>
  )
}
