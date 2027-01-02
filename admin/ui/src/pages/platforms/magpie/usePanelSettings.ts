import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue'
import { getMagpieSettings, saveMagpieSettings, type MagpiePolicy, type MagpieSettings } from '@/api/magpie'
import { useConfirm } from '@/composables/useConfirm'
import { usePanelLabels } from './PanelLabels'
import { validatedPolicy } from './TransferData'

const levels = ['off', 'normal', 'strict'] as const
type Notice = 'conflict' | 'loadError' | 'saveError' | 'unavailable' | 'invalid'

function checked(raw: MagpieSettings): MagpieSettings {
  if (typeof raw?.revision !== 'string' || !/^[a-f0-9]{64}$/.test(raw.revision) ||
    typeof raw.enabled !== 'boolean' || typeof raw.master !== 'boolean' ||
    !Array.isArray(raw.kinds) || !raw.kinds.length || new Set(raw.kinds).size !== raw.kinds.length ||
    !raw.kinds.every(k => typeof k === 'string' && /^[A-Z][A-Z0-9_]*$/.test(k))) {
    throw new Error('invalid settings')
  }
  return { revision: raw.revision, enabled: raw.enabled, master: raw.master, kinds: [...raw.kinds],
    ...validatedPolicy(raw, raw.kinds) }
}

function key(s: MagpieSettings) {
  const actions = Object.entries(s.actions).sort(([a], [b]) => a.localeCompare(b))
  return JSON.stringify([s.enabled, s.mode, actions, s.options])
}

function report(cause: unknown, fallback: Notice): Notice {
  const code = cause && typeof cause === 'object' && 'status' in cause ? cause.status : 0
  if (code === 503) return 'unavailable'
  if (code === 409) return 'conflict'
  if (code === 422 || code === 413) return 'invalid'
  return fallback
}

export function usePanelSettings(exit: (dismiss: boolean) => void) {
  const labels = usePanelLabels()
  const confirm = useConfirm()
  const original = shallowRef<MagpieSettings>()
  const draft = ref<MagpieSettings>()
  const loading = ref(false)
  const saving = ref(false)
  const saved = ref(false)
  const editing = ref(false)
  const importing = ref(false)
  const asking = ref(false)
  const message = ref<Notice>()
  const version = ref(0)
  let request: AbortController | undefined
  let disposed = false

  const incomplete = computed(() => editing.value || importing.value)
  const changed = computed(() => !!original.value && !!draft.value && key(original.value) !== key(draft.value))
  const dirty = computed(() => incomplete.value || changed.value)
  const busy = computed(() => loading.value || saving.value || asking.value)
  // A failed reload after a conflict must not unlock a draft based on a stale revision.
  const canSave = computed(() => changed.value && !incomplete.value && !busy.value && !message.value)
  function warnOnUnload(event: BeforeUnloadEvent) {
    event.preventDefault()
    event.returnValue = ''
  }
  watch(dirty, (pending, _, onCleanup) => {
    if (!pending || typeof window === 'undefined') return
    window.addEventListener('beforeunload', warnOnUnload)
    onCleanup(() => window.removeEventListener('beforeunload', warnOnUnload))
  }, { flush: 'sync' })
  watch([draft, incomplete], () => {
    saved.value = false
    if (message.value === 'invalid') message.value = undefined
  }, { deep: true, flush: 'sync' })

  function accept(data: MagpieSettings) {
    original.value = data
    draft.value = checked(data)
    message.value = undefined
    editing.value = importing.value = false
    version.value++
  }

  async function discard() {
    if (!dirty.value) return true
    asking.value = true
    try {
      const yes = await confirm({ title: labels.value.discardTitle, message: labels.value.discardInfo,
        okText: labels.value.discard, danger: true })
      return yes && !disposed
    } finally { asking.value = false }
  }

  async function load() {
    if (busy.value || !await discard()) return
    request?.abort()
    const current = request = new AbortController()
    message.value = undefined
    loading.value = true
    saved.value = false
    try {
      const result = checked(await getMagpieSettings(current.signal))
      if (!disposed && request === current) accept(result)
    } catch (cause) {
      if (!disposed && request === current) message.value = report(cause, 'loadError')
    } finally {
      if (request === current) {
        request = undefined
        loading.value = false
      }
    }
  }

  async function leave(dismiss: boolean) {
    if (asking.value || saving.value || !await discard()) return
    if (!disposed) exit(dismiss)
  }

  async function reset() {
    if (!busy.value && original.value && await discard()) accept(original.value)
  }

  function apply(policy: MagpiePolicy) {
    if (!busy.value && !editing.value && draft.value) {
      const { mode, options, actions } = policy
      Object.assign(draft.value, { mode, options, actions })
    }
  }

  async function save() {
    const prior = original.value
    if (!prior || !draft.value || !canSave.value) return
    saving.value = true
    saved.value = false
    message.value = undefined
    try {
      const target = checked(draft.value)
      const disable = prior.enabled && !target.enabled
      const reduce = levels.indexOf(target.mode) < levels.indexOf(prior.mode) ||
        target.options.allow.some(word => !prior.options.allow.includes(word))
      if (disable || reduce) {
        const ok = await confirm({ title: labels.value.reduceTitle,
          message: disable ? labels.value.disabled : labels.value.reduce, danger: true, okText: labels.value.apply })
        if (!ok || disposed) return
      }
      const receipt = checked(await saveMagpieSettings(target))
      if (disposed) return
      if (key(receipt) !== key(target) || receipt.master !== target.master ||
        receipt.revision === target.revision || receipt.kinds.join() !== target.kinds.join()) {
        throw new Error('settings not confirmed')
      }
      accept(receipt)
      saved.value = true
    } catch (cause) {
      if (!disposed) message.value = report(cause, 'saveError')
    } finally { saving.value = false }
  }

  void load()
  onScopeDispose(() => { disposed = true; request?.abort() })
  return { labels, draft, original, levels, version, editing, importing, loading, saving, busy, saved, changed,
    message, dirty, incomplete, canSave, load, save, leave, reset, apply }
}
