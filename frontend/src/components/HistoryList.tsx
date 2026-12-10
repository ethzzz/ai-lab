import type { HistoryItemView } from '../hooks/useHistory'

interface Props {
  items: HistoryItemView[]
  activeId?: number | null
  emptyText: string
  deleteTitle?: string
  selectable?: boolean
  selectedIds?: ReadonlySet<number>
  onToggleSelect?: (id: number) => void
  onOpen: (id: number) => void
  onDelete: (id: number) => void
}

// 通用历史列表（会话 / 简历 / 命令复用），置于 .side-list 容器内。
export default function HistoryList({
  items,
  activeId,
  emptyText,
  deleteTitle = '删除',
  selectable = false,
  selectedIds,
  onToggleSelect,
  onOpen,
  onDelete,
}: Props) {
  if (!items.length) return <div className="sess-empty">{emptyText}</div>
  return (
    <>
      {items.map((it) => {
        const checked = selectable && !!selectedIds?.has(it.id)
        const cls =
          'sess' +
          (!selectable && it.id === activeId ? ' active' : '') +
          (checked ? ' selected' : '')
        return (
          <div
            key={it.id}
            className={cls}
            onClick={() => (selectable ? onToggleSelect?.(it.id) : onOpen(it.id))}
          >
            {selectable && (
              <input
                type="checkbox"
                className="sess-check"
                checked={checked}
                aria-label={`选择 ${it.title}`}
                onClick={(e) => e.stopPropagation()}
                onChange={() => onToggleSelect?.(it.id)}
              />
            )}
            <span className="sess-title" title={it.tooltip}>
              {it.title}
            </span>
            {!selectable && (
              <button
                className="sess-del"
                title={deleteTitle}
                onClick={(e) => {
                  e.stopPropagation()
                  onDelete(it.id)
                }}
              >
                ✕
              </button>
            )}
          </div>
        )
      })}
    </>
  )
}
