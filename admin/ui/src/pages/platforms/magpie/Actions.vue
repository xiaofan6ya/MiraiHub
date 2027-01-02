<!-- Adapted from yetone/magpie e004e9c, plugins/redact/settings.js (MIT). -->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { RotateCcw, Search, X } from 'lucide-vue-next'
import { useConfirm } from '@/composables/useConfirm'
import type { PrivacyActions, PrivacyMode } from '@/api/plugins'
import { useI18n, type MessageKey } from '@/i18n'

const props = defineProps<{ mode: PrivacyMode; kinds: string[]; disabled?: boolean }>()
const actions = defineModel<PrivacyActions>({ required: true })
const confirm = useConfirm()
const pending = ref(false)
const locked = computed(() => props.disabled || pending.value)
const search = ref('')
const searchField = ref<HTMLInputElement>()
const warnings = computed(() => props.kinds.filter(k => actions.value[k] === 'warn').length)
const { t, locale } = useI18n()
const labels = computed(() => locale.value === 'zh-CN'
  ? { save: '更改将在保存后生效。', reset: '全部恢复默认', clear: '清除搜索' }
  : { save: 'Changes apply after saving.', reset: 'Reset all to defaults', clear: 'Clear search' })

// Match OutboundPrivacyDrawer's three levels. Here "off" means basic protection.
const levels = ['off', 'normal', 'strict'] as const
const common = ['API_KEY', 'TOKEN', 'PASSWORD', 'PRIVATE_KEY', 'SECRET']
const normal = new Set(['EMAIL', 'PHONE', 'ID_CARD', 'BANK_CARD', 'SSN', 'PASSPORT', 'IBAN', 'BIRTHDAY', 'MAC', 'SERIAL'])
const strict = new Set(['USCC', 'USERNAME', 'HOSTNAME', 'IP', 'BUCKET'])
const choices = ['mask', 'warn', 'block'] as const

function name(kind: string) {
  const key = `privacy.kind.${kind}` as MessageKey
  const label = t(key)
  return label === key ? kind : label
}

const groups = computed(() => {
  const query = search.value.trim().toLowerCase()
  const visible = [...new Set(props.kinds)].filter(k => (name(k) + ' ' + k).toLowerCase().includes(query))
  const byLevel: Record<PrivacyMode, string[]> = {
    off: common.filter(k => visible.includes(k)), normal: [], strict: [],
  }
  for (const k of visible) {
    if (!common.includes(k)) byLevel[strict.has(k) ? 'strict' : normal.has(k) ? 'normal' : 'off'].push(k)
  }
  return levels.map((level, i) => ({
    level, kinds: byLevel[level], inactive: i > levels.indexOf(props.mode),
  })).filter(group => group.kinds.length)
})

// A confirmation belongs to the draft that opened it, even if its replacement
// has the same categories. Never apply a delayed answer after a save or close.
let revision = 0
function invalidate() { revision++ }
watch(actions, invalidate, { deep: true })
watch([() => props.kinds.join('|'), () => props.mode, () => props.disabled], invalidate)
onBeforeUnmount(invalidate)

async function choose(kind: string, action: typeof choices[number], event: MouseEvent) {
  if (locked.value || !props.kinds.includes(kind) || action === (actions.value[kind] ?? 'mask')) return
  if (action === 'warn') {
    const version = revision
    const button = event.currentTarget as HTMLButtonElement
    pending.value = true
    try {
      const approved = await confirm({
        title: t('privacy.warnTitle', { name: name(kind) }), message: t('privacy.warnMessage'),
        okText: t('privacy.warnConfirm'), danger: true,
      })
      if (!approved || props.disabled || version !== revision) return
    } finally {
      pending.value = false
      if (version === revision) void nextTick(() => button.focus({ preventScroll: true }))
    }
  }
  const next = { ...actions.value }
  if (action === 'mask') delete next[kind]
  else next[kind] = action
  actions.value = next
}

function reset() {
  if (!locked.value) actions.value = {}
}

function clearSearch() {
  search.value = ''
  searchField.value?.focus()
}
</script>

<template>
  <section class="actions" :aria-label="t('privacy.categories', { count: kinds.length })">
    <div class="head">
      <h3>{{ t('privacy.categories', { count: kinds.length }) }}</h3>
      <span v-if="warnings" class="warn">{{ t('privacy.warnCount', { count: warnings }) }}</span>
      <button type="button" data-reset :disabled="locked || !Object.keys(actions).length" @click="reset">
        <RotateCcw :size="14" aria-hidden="true" />{{ labels.reset }}
      </button>
    </div>
    <p>{{ t('privacy.kindHint') }} {{ labels.save }}</p>
    <p class="warn">{{ t('privacy.warnHint') }}</p>
    <div class="search">
      <Search :size="16" aria-hidden="true" />
      <input
        ref="searchField" v-model="search" type="search" autocomplete="off" spellcheck="false"
        :placeholder="t('privacy.kindSearch')" :aria-label="t('privacy.kindSearch')" @keydown.enter.prevent
      />
      <button v-if="search" type="button" :aria-label="labels.clear" @click="clearSearch">
        <X :size="16" aria-hidden="true" />
      </button>
    </div>
    <p v-if="!groups.length" role="status">{{ t('privacy.noKind') }}</p>
    <section v-for="group in groups" :key="group.level" :data-level="group.level">
      <h4>
        {{ t(`privacy.level.${group.level}`) }}
        <span v-if="group.inactive"> · {{ t('privacy.inactive') }}</span>
      </h4>
      <div v-for="kind in group.kinds" :key="kind" class="row" :data-kind="kind">
        <div class="kind">{{ name(kind) }}<code>{{ kind }}</code></div>
        <div class="segment" role="group" :aria-label="name(kind)">
          <button
            v-for="action in choices" :key="action" type="button" :data-action="action" :disabled="locked"
            :aria-pressed="(actions[kind] ?? 'mask') === action" @click="choose(kind, action, $event)"
          >{{ t(`privacy.${action}`) }}</button>
        </div>
      </div>
    </section>
  </section>
</template>

<style scoped>
.actions {
  min-width: 0; container-type: inline-size; color: var(--fg); font-size: var(--fs-small);
  line-height: 1.5; overflow-wrap: anywhere;
}
button {
  appearance: none; background: none; padding: 0; min-height: 32px; border: none; font: inherit;
  color: var(--brand); display: inline-flex; justify-content: center; align-items: center;
  gap: var(--sp-1); cursor: pointer;
}
button:disabled { opacity: .65; cursor: default; }
button:focus-visible, .search:focus-within { outline: 2px solid var(--brand); outline-offset: 2px; }
.head, .search, .row { display: flex; align-items: center; gap: var(--sp-2) var(--sp-3); }
.head { flex-wrap: wrap; margin-bottom: var(--sp-1); }
h3, h4, p { margin: 0; }
h3 { font-size: var(--fs-body); font-weight: 600; }
.head button { margin-inline-start: auto; }
.head button:enabled:hover { text-decoration: underline; }
p, h4 span, code { font-weight: 400; color: var(--fg-2); }
.warn, .segment [data-action=warn][aria-pressed=true] { color: color-mix(in srgb, var(--warn) 68%, var(--fg)); }
.search {
  margin: var(--sp-3) 0; gap: var(--sp-2); padding-inline: var(--sp-3) var(--sp-1);
  border: 1px solid var(--border-strong); border-radius: var(--r-ctl);
  background: var(--surface); color: var(--fg-2);
}
.search button { width: 32px; }
input {
  min-width: 0; flex: 1; border: 0; outline: 0; background: transparent;
  padding: 0; font: inherit; color: var(--fg); min-height: 36px;
}
input::placeholder { color: var(--fg-2); }
input::-webkit-search-cancel-button { appearance: none; }
h4 {
  padding: var(--sp-2) 0; margin-top: var(--sp-2); color: var(--fg);
  font-size: var(--fs-small); font-weight: 600;
}
.row { justify-content: space-between; padding: var(--sp-2) 0; border-top: 1px solid var(--border); }
.kind { min-width: 0; display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 var(--sp-2); font-weight: 500; }
code { font-family: var(--font-mono); font-size: var(--fs-tiny); }
.segment {
  display: grid; grid-template-columns: auto auto auto; flex-shrink: 0; padding: 3px;
  border-radius: var(--r-ctl); background: var(--surface-2);
}
.segment button { border-radius: var(--r-chip); color: var(--fg-2); padding: var(--sp-1) var(--sp-3); }
.segment button:enabled:hover { color: var(--brand-hover); background: var(--surface-hover); }
.segment button[aria-pressed=true] {
  color: var(--fg); background: var(--surface); box-shadow: var(--shadow-1); font-weight: 600;
}
.segment [data-action=block][aria-pressed=true] { color: var(--danger); }
@container (max-width: 560px) {
  .row { display: grid; grid-template-columns: minmax(0, 1fr); padding: var(--sp-3) 0; }
  .segment { grid-template-columns: minmax(0, 1fr) minmax(0, 2fr) minmax(0, 1.6fr); }
  .segment button { padding-inline: var(--sp-1); min-height: 36px; }
}
@media (forced-colors: active) {
  .segment [aria-pressed=true] { outline: 2px solid Highlight; outline-offset: -2px; }
}
</style>
