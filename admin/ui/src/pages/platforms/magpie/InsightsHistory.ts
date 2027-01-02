// Adapted from yetone/magpie e004e9c, plugins/redact/page.js (MIT).
import { computed, onDeactivated, onScopeDispose, ref, shallowRef } from 'vue'
import { getMagpieHistory, type MagpieHistory, type MagpieHit } from '@/api/magpie'
import { usePolling } from '@/composables/usePolling'
import { t, type MessageKey } from '@/i18n'

type Action = MagpieHit['action'] | ''
type Read = 'load' | 'more' | 'refresh' | 'poll'
const count = (n: number) => Number.isSafeInteger(n) && n >= 0

function validHit(hit: MagpieHit) {
  if (!hit || typeof hit.kind !== 'string' || !/^[A-Z][A-Z0-9_]*$/.test(hit.kind)) return false
  const key = `privacy.kind.${hit.kind}` as MessageKey
  return (hit.kind === 'TERM' || hit.kind === 'CUSTOM' || t(key) !== key) &&
    ['word', 'rule', 'yours', 'known'].includes(hit.by) && ['mask', 'warn', 'block'].includes(hit.action) &&
    count(hit.count) && hit.count > 0
}

function validHistory(page: MagpieHistory, days: number, before?: number) {
  return page?.days === days && typeof page.more === 'boolean' &&
    [page.masked, page.requests, page.warned, page.blocked, page.restored, page.unresolved].every(count) &&
    Array.isArray(page.series) && page.series.length === days && page.series.every(day =>
      day && typeof day.day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(day.day) &&
      Number.isFinite(Date.parse(day.day)) && count(day.masked) && count(day.requests)) &&
    Array.isArray(page.groups) && page.groups.every(validHit) &&
    Array.isArray(page.records) && (!page.more || page.records.length > 0) &&
    page.records.every((item, index) => item && count(item.id) && item.id > 0 &&
      (index ? item.id < page.records[index - 1].id : !before || item.id < before) &&
      count(item.at) && item.at <= 253402271999 && count(item.restored) && count(item.unresolved) &&
      ['off', 'normal', 'strict'].includes(item.mode) && ['blocked', 'finished', 'closed'].includes(item.result) &&
      Array.isArray(item.hits) && item.hits.length > 0 && item.hits.every(validHit))
}

// A category may have several detection sources and actions. Never count these as distinct values.
export function rankKinds(hits: MagpieHit[]) {
  const groups = new Map<string, { kind: string; total: number; hits: MagpieHit[] }>()
  for (const hit of hits) {
    const group = groups.get(hit.kind) ?? { kind: hit.kind, total: 0, hits: [] }
    group.hits.push(hit)
    group.total += hit.count
    groups.set(hit.kind, group)
  }
  return Array.from(groups.values()).sort((a, b) => b.total - a.total)
}

export function useInsightsHistory() {
  const days = ref<7 | 30>(7)
  const kind = ref('')
  const action = ref<Action>('')
  const byKind = ref(false)
  const expanded = ref<string | number | null>(null)
  const history = shallowRef<MagpieHistory | null>(null)
  const pending = ref<Read | null>(null)
  const failure = ref<{ retry: Read; unavailable: boolean } | null>(null)
  const paged = ref(false)
  const paused = computed(() => expanded.value !== null || paged.value || !!failure.value)
  const kinds = computed(() => [...new Set([...(history.value?.groups.map(hit => hit.kind) ?? []), kind.value].filter(Boolean))])
  const groups = computed(() => rankKinds((history.value?.groups ?? []).filter(hit =>
    (!kind.value || hit.kind === kind.value) && (!action.value || hit.action === action.value))))
  let current: AbortController | undefined

  function cancel() {
    current?.abort()
    current = undefined
    pending.value = null
  }

  async function read(operation: Read = 'refresh') {
    const previous = history.value
    const before = operation === 'more' ? previous?.records.at(-1)?.id : undefined
    if (operation === 'more' && (!before || !previous?.more)) return
    cancel()
    const request = new AbortController()
    current = request
    pending.value = operation
    failure.value = null
    try {
      const page = await getMagpieHistory({
        days: days.value,
        ...(kind.value && { kind: kind.value }),
        ...(action.value && { action: action.value }),
        ...(before && { before }),
      }, request.signal)
      if (request !== current) return
      if (!validHistory(page, days.value, before)) throw new Error()
      if (before && previous) {
        history.value = { ...page, records: [...previous.records, ...page.records] }
        paged.value = true
      } else {
        history.value = page
        expanded.value = null
        paged.value = false
      }
    } catch (cause) {
      if (request !== current) return
      failure.value = {
        retry: operation,
        unavailable: !!cause && typeof cause === 'object' && 'status' in cause && cause.status === 503,
      }
    } finally {
      if (request === current) {
        current = undefined
        pending.value = null
      }
    }
  }

  function filter(nextKind: string, nextAction: Action) {
    if (nextKind === kind.value && nextAction === action.value) return
    if (nextKind && !kinds.value.includes(nextKind)) return
    kind.value = nextKind
    action.value = nextAction
    expanded.value = null
    paged.value = false
    // The overview and groups cover the entire period. Only records depend on filters.
    if (history.value) history.value = { ...history.value, records: [], more: false }
    void read('load')
  }

  function range(next: 7 | 30) {
    if (days.value === next) return
    days.value = next
    history.value = null
    expanded.value = null
    paged.value = false
    kind.value = ''
    action.value = ''
    void read('load')
  }

  function toggle(id: string | number) {
    if (pending.value === 'poll' || pending.value === 'refresh') cancel()
    expanded.value = expanded.value === id ? null : id
  }

  function view(categories: boolean, selected?: string) {
    byKind.value = categories
    expanded.value = null
    if (selected) filter(selected, action.value)
  }

  const poll = usePolling(() => {
    if (!pending.value && !paused.value) return read(history.value ? 'poll' : 'load')
  }, 15000)
  poll.start()
  onDeactivated(cancel)
  onScopeDispose(cancel)

  return {
    days, kind, action, byKind, expanded, history, pending, failure, paused, kinds, groups,
    read, filter, range, toggle, view,
  }
}
