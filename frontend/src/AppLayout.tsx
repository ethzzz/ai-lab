import { useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'

import { getModels } from './api/chat'
import type { Template, ViewKey } from './api/types'
import Header from './components/Header'
import Sidebar from './components/Sidebar'
import type { PaneProps } from './components/Sidebar'
import AgentView from './features/agent/AgentView'
import { useAgent } from './features/agent/useAgent'
import ChatView from './features/chat/ChatView'
import { useChat } from './features/chat/useChat'
import CmdgenView from './features/cmdgen/CmdgenView'
import { useCmdgen } from './features/cmdgen/useCmdgen'
import ResumeView from './features/resume/ResumeView'
import { useResume } from './features/resume/useResume'
import StudyView from './features/study/StudyView'
import { useStudy } from './features/study/useStudy'
import { viewFromPath } from './routes'

/**
 * 常驻布局（保状态的关键）。
 *
 * 四个视图的 hook（useChat / useAgent / useResume / useCmdgen）与 model/预设状态全部挂在这一层，
 * 路由**只决定 #main 内哪个 .view 可见**：全部 .view 与 .side-pane 始终挂载、仅用 hidden 显隐，
 * 切换标签时正在流式执行的会话或 Agent 推理树均不会丢失。
 */
export default function AppLayout() {
  const location = useLocation()
  const [model, setModel] = useState('')
  const [templates, setTemplates] = useState<Template[]>([])
  const [template, setTemplate] = useState('')
  const [mobileSidebar, setMobileSidebar] = useState(false)

  const chat = useChat(template)
  const study = useStudy()
  const agent = useAgent()
  const resume = useResume()
  const cmdgen = useCmdgen()

  const view: ViewKey = viewFromPath(location.pathname)

  useEffect(() => {
    document.body.dataset.view = view
  }, [view])

  useEffect(() => {
    getModels()
      .then((j) => {
        setModel(j.model)
        setTemplates(j.templates || [])
        if (j.templates && j.templates.length) setTemplate(j.templates[0].key)
      })
      .catch(() => {
        /* 静默失败（401 已在 client 内跳转登录） */
      })
  }, [])

  const lastViewRef = useRef<ViewKey | null>(null)
  const studyEnsureLoaded = study.ensureLoaded
  const studyReload = study.reloadHistory
  const studyApplyDeepLink = study.applyDeepLink
  const agentEnsureTools = agent.ensureToolsLoaded
  const agentReload = agent.reloadHistory
  const resumeReload = resume.reloadHistory
  const cmdgenReload = cmdgen.reloadHistory
  useEffect(() => {
    if (view === 'study' && location.search) {
      studyApplyDeepLink(location.search)
    }
  }, [view, location.search, studyApplyDeepLink])
  useEffect(() => {
    if (lastViewRef.current === view) return
    lastViewRef.current = view
    if (view === 'study') {
      void studyEnsureLoaded()
      void studyReload()
    }
    if (view === 'agent') {
      void agentEnsureTools()
      void agentReload()
    }
    if (view === 'resume') void resumeReload()
    if (view === 'cmdgen') void cmdgenReload()
  }, [
    view,
    studyEnsureLoaded,
    studyReload,
    agentEnsureTools,
    agentReload,
    resumeReload,
    cmdgenReload,
  ])

  const chatPane: PaneProps = {
    newLabel: '＋ 新建会话',
    onNew: chat.onNewSession,
    items: chat.sessions,
    emptyText: '暂无会话，点上方新建或直接提问',
    deleteTitle: '删除会话',
    activeId: chat.sessionId,
    disabled: chat.busy,
    searchable: true,
    onOpen: chat.onOpenSession,
    onDelete: chat.onDeleteSession,
    onBatchDelete: chat.onBatchDeleteSessions,
    onBatchExport: chat.onBatchExportSessions,
  }
  const studyPane: PaneProps = {
    newLabel: '＋ 新建伴学会话',
    onNew: study.onNew,
    items: study.history,
    emptyText: '暂无伴学会话，点右侧示例或直接提问',
    deleteTitle: '删除伴学会话',
    activeId: study.activeId,
    disabled: study.phase === 'running',
    searchable: true,
    onOpen: study.onOpenHistory,
    onDelete: study.onDeleteHistory,
    onBatchDelete: study.onBatchDeleteHistory,
    onBatchExport: study.onBatchExportHistory,
  }
  const agentPane: PaneProps = {
    newLabel: '＋ 新建推理',
    onNew: agent.onNew,
    items: agent.history,
    emptyText: '暂无推理轨迹，可点右侧卡片演练',
    deleteTitle: '删除轨迹',
    activeId: agent.activeId,
    onOpen: agent.onOpenHistory,
    onDelete: agent.onDeleteHistory,
  }
  const resumePane: PaneProps = {
    newLabel: '＋ 新建优化',
    onNew: resume.onNew,
    items: resume.history,
    emptyText: '暂无优化记录',
    deleteTitle: '删除记录',
    onOpen: resume.onOpenHistory,
    onDelete: resume.onDeleteHistory,
  }
  const cmdgenPane: PaneProps = {
    newLabel: '＋ 新建查询',
    onNew: cmdgen.onNew,
    items: cmdgen.history,
    emptyText: '暂无查询记录',
    deleteTitle: '删除记录',
    onOpen: cmdgen.onOpenHistory,
    onDelete: cmdgen.onDeleteHistory,
  }

  return (
    <>
      <Header
        view={view}
        model={model}
        templates={templates}
        template={template}
        onTemplateChange={setTemplate}
        onToggleSidebar={() => setMobileSidebar((o) => !o)}
      />
      <div id="layout">
        <Sidebar
          view={view}
          chat={chatPane}
          study={studyPane}
          agent={agentPane}
          resume={resumePane}
          cmdgen={cmdgenPane}
          mobileOpen={mobileSidebar}
          onCloseMobile={() => setMobileSidebar(false)}
        />
        <div id="main">
          <ChatView
            c={chat}
            hidden={view !== 'chat'}
            model={model}
            templates={templates}
            template={template}
            onTemplateChange={setTemplate}
          />
          <StudyView s={study} hidden={view !== 'study'} />
          <AgentView a={agent} hidden={view !== 'agent'} />
          <ResumeView r={resume} hidden={view !== 'resume'} />
          <CmdgenView g={cmdgen} hidden={view !== 'cmdgen'} />
        </div>
      </div>
    </>
  )
}
