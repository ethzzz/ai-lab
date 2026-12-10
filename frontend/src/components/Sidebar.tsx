import { useEffect, useState } from 'react'
import type { ViewKey } from '../api/types'
import type { HistoryItemView } from '../hooks/useHistory'
import HistoryList from './HistoryList'

export interface PaneProps {
  newLabel: string
  onNew: () => void
  items: HistoryItemView[]
  emptyText: string
  deleteTitle?: string
  activeId?: number | null
  disabled?: boolean
  onOpen: (id: number) => void
  onDelete: (id: number) => void
  onBatchDelete?: (ids: number[]) => Promise<boolean>
  onBatchExport?: (ids: number[]) => Promise<boolean>
}

interface Props {
  view: ViewKey
  chat: PaneProps
  agent: PaneProps
  resume: PaneProps
  cmdgen: PaneProps
}

function Pane({ hidden, p }: { hidden: boolean; p: PaneProps }) {
  const canBatch = !!p.onBatchDelete
  const [managing, setManaging] = useState(false)
  const [selected, setSelected] = useState<Set<number>>(() => new Set())
  const [working, setWorking] = useState(false)

  // 列表变化时自动剔除已不存在的勾选 ID；空列表时退出管理态
  useEffect(() => {
    if (!p.items.length) {
      setManaging(false)
      setSelected(new Set())
      return
    }
    const valid = new Set(p.items.map((it) => it.id))
    setSelected((prev) => {
      let changed = false
      const next = new Set<number>()
      for (const id of prev) {
        if (valid.has(id)) next.add(id)
        else changed = true
      }
      return changed ? next : prev
    })
  }, [p.items])

  const allSelected = p.items.length > 0 && selected.size === p.items.length

  const toggleItem = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const toggleAll = () => {
    if (allSelected) setSelected(new Set())
    else setSelected(new Set(p.items.map((it) => it.id)))
  }

  const invertSelection = () => {
    setSelected((prev) => {
      const next = new Set<number>()
      for (const it of p.items) {
        if (!prev.has(it.id)) next.add(it.id)
      }
      return next
    })
  }

  const exitManage = () => {
    setManaging(false)
    setSelected(new Set())
  }

  const handleBatchDelete = async () => {
    if (!p.onBatchDelete || !selected.size || working || p.disabled) return
    setWorking(true)
    try {
      const ok = await p.onBatchDelete(Array.from(selected))
      if (ok) exitManage()
    } finally {
      setWorking(false)
    }
  }

  const handleBatchExport = async () => {
    if (!p.onBatchExport || !selected.size || working) return
    setWorking(true)
    try {
      await p.onBatchExport(Array.from(selected))
    } finally {
      setWorking(false)
    }
  }

  return (
    <div className="side-pane" hidden={hidden}>
      {!managing ? (
        <div className="side-head">
          <button className="side-new" onClick={p.onNew} disabled={p.disabled}>
            {p.newLabel}
          </button>
          {canBatch && (
            <button
              type="button"
              className="side-manage-btn"
              title="批量管理会话"
              disabled={!p.items.length || p.disabled}
              onClick={() => setManaging(true)}
            >
              管理
            </button>
          )}
        </div>
      ) : (
        <div className="side-batch-bar">
          <button type="button" className="side-batch-btn" onClick={toggleAll}>
            {allSelected ? '取消全选' : '全选'}
          </button>
          <button type="button" className="side-batch-btn" onClick={invertSelection}>
            反选
          </button>
          <button type="button" className="side-batch-btn side-batch-done" onClick={exitManage}>
            完成
          </button>
        </div>
      )}

      <div className="side-list">
        <HistoryList
          items={p.items}
          activeId={p.activeId}
          emptyText={p.emptyText}
          deleteTitle={p.deleteTitle}
          selectable={managing}
          selectedIds={selected}
          onToggleSelect={toggleItem}
          onOpen={p.onOpen}
          onDelete={p.onDelete}
        />
      </div>

      {managing && (
        <div className="side-batch-foot">
          <span className="side-batch-count">
            已选 <b>{selected.size}</b> / {p.items.length}
          </span>
          <div className="side-batch-actions">
            {p.onBatchExport && (
              <button
                type="button"
                className="side-batch-export"
                disabled={!selected.size || working}
                onClick={handleBatchExport}
              >
                导出 MD
              </button>
            )}
            <button
              type="button"
              className="side-batch-del"
              disabled={!selected.size || working || p.disabled}
              onClick={handleBatchDelete}
            >
              删除{selected.size ? ` (${selected.size})` : ''}
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

// 左侧栏：四个视图的历史 pane，按当前视图显隐（复用同一 Pane + HistoryList）。
export default function Sidebar({ view, chat, agent, resume, cmdgen }: Props) {
  return (
    <aside id="sidebar">
      <Pane hidden={view !== 'chat'} p={chat} />
      <Pane hidden={view !== 'agent'} p={agent} />
      <Pane hidden={view !== 'resume'} p={resume} />
      <Pane hidden={view !== 'cmdgen'} p={cmdgen} />
    </aside>
  )
}
