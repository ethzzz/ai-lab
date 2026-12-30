/**
 * 同源安全同步 NoteLab 统一记忆库（localStorage: notelab.memory.v1）。
 *
 * 与 `notelab-c/packages/shared/syncStore.ts` 保持完全一致的 LWW + 墓碑合并规则：
 * - 当伴学 Agent HITL 审批写入云端 `/api/c/game/save?game=memory` 成功后，
 *   把新写入的 `written_items` 与远端 `tombstones` 按逻辑键 `kind:title` 安全合入本机 localStorage，
 *   并广播 `notelab:memory-changed` 事件；打开 `/tools/flashcards` 立即可复习，且绝不覆盖用户既有摘录/片段/习惯。
 */

const STORE_KEY = 'notelab.memory.v1'
const EVENT_NAME = 'notelab:memory-changed'
const TOMBSTONE_TTL_MS = 180 * 24 * 60 * 60 * 1000
const TOMBSTONE_MAX = 1000

export interface NotelabMemoryItem {
  id: string
  kind: string
  title: string
  body: string
  tags: string[]
  createdAt: number
  updatedAt: number
  extra?: Record<string, unknown>
  seeded?: boolean
}

export interface NotelabTombstone {
  key: string
  at: number
}

interface StoredMemory {
  items: NotelabMemoryItem[]
  tombstones: NotelabTombstone[]
  syncedAt?: number
}

function keyOf(it: Pick<NotelabMemoryItem, 'kind' | 'title'>): string {
  return `${it.kind}:${it.title}`
}

function readLocal(): StoredMemory {
  if (typeof window === 'undefined') return { items: [], tombstones: [] }
  try {
    const raw = window.localStorage.getItem(STORE_KEY)
    if (!raw) return { items: [], tombstones: [] }
    const parsed = JSON.parse(raw) as Partial<StoredMemory>
    return {
      items: Array.isArray(parsed?.items) ? parsed.items : [],
      tombstones: Array.isArray(parsed?.tombstones) ? parsed.tombstones : [],
      syncedAt: typeof parsed?.syncedAt === 'number' ? parsed.syncedAt : undefined,
    }
  } catch {
    return { items: [], tombstones: [] }
  }
}

export function mergeApprovedFlashcardsIntoLocal(
  writtenItems: NotelabMemoryItem[],
  remoteTombstones: NotelabTombstone[] = [],
): number {
  if (typeof window === 'undefined' || !writtenItems.length) return 0
  const local = readLocal()

  const tombMap = new Map<string, number>()
  for (const t of [...local.tombstones, ...remoteTombstones]) {
    if (!t || typeof t.key !== 'string') continue
    const prev = tombMap.get(t.key)
    if (prev === undefined || t.at > prev) tombMap.set(t.key, t.at)
  }

  const maxAt = (list: NotelabMemoryItem[], key: string): number => {
    let m = 0
    for (const it of list) {
      if (keyOf(it) === key && it.updatedAt > m) m = it.updatedAt
    }
    return m
  }

  const byKey = new Map<string, NotelabMemoryItem>()
  for (const it of writtenItems) {
    const k = keyOf(it)
    const prev = byKey.get(k)
    if (!prev || it.updatedAt > prev.updatedAt) byKey.set(k, it)
  }
  for (const it of local.items) {
    const k = keyOf(it)
    const prev = byKey.get(k)
    if (!prev || it.updatedAt > prev.updatedAt) byKey.set(k, it)
  }

  const mergedItems: NotelabMemoryItem[] = []
  for (const [k, it] of byKey) {
    const at = tombMap.get(k)
    if (at !== undefined && maxAt(writtenItems, k) <= at && maxAt(local.items, k) <= at) {
      continue
    }
    mergedItems.push(it)
  }
  mergedItems.sort((a, b) => b.updatedAt - a.updatedAt || keyOf(a).localeCompare(keyOf(b)))

  const cutoff = Date.now() - TOMBSTONE_TTL_MS
  let tombstones: NotelabTombstone[] = [...tombMap]
    .map(([key, at]) => ({ key, at }))
    .filter((t) => t.at >= cutoff)
  if (tombstones.length > TOMBSTONE_MAX) {
    tombstones = tombstones.sort((a, b) => b.at - a.at).slice(0, TOMBSTONE_MAX)
  }
  tombstones.sort((a, b) => a.key.localeCompare(b.key))

  try {
    window.localStorage.setItem(
      STORE_KEY,
      JSON.stringify({ items: mergedItems, tombstones, syncedAt: Date.now() }),
    )
    window.dispatchEvent(new Event(EVENT_NAME))
  } catch {
    /* localStorage 配额满时静默降级，云端已成功落盘 */
  }
  return mergedItems.length
}
