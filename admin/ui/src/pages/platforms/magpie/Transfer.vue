<!-- Adapted from yetone/magpie e004e9c, plugins/redact/settings.js and redact.css (MIT). -->
<script setup lang="ts">
import { computed, onBeforeUnmount, onDeactivated, ref, shallowRef, watch } from 'vue'
import { Download, Upload } from 'lucide-vue-next'
import type { MagpiePolicy } from '@/api/magpie'
import { useI18n } from '@/i18n'
import { copyText } from '@/composables/useCopy'
import { exportPolicy, importPolicy, maxTransferBytes, TransferError } from './TransferData'
import { useTransferLabels } from './TransferLabels'

const props = defineProps<{ policy: MagpiePolicy; kinds: string[]; disabled?: boolean }>()
const emit = defineEmits<{ apply: [policy: MagpiePolicy]; editing: [pending: boolean] }>()
const { t } = useI18n()
const label = useTransferLabels()
const section = ref<'import' | 'export' | null>(null)
const incoming = shallowRef<MagpiePolicy | null>(null)
const approved = ref(false)
const busy = ref(false)
const file = ref<HTMLInputElement>()
const error = ref<keyof typeof label.value>()
const status = ref<keyof typeof label.value>()
const totals = computed(() => {
  const data = incoming.value
  if (!data) return null
  const actions = Object.values(data.actions)
  return {
    words: data.options.words.length, rules: data.options.rules.length, allow: data.options.allow.length,
    warn: actions.filter(a => a === 'warn').length, block: actions.filter(a => a === 'block').length,
  }
})
const levels = ['off', 'normal', 'strict']
const weaker = computed(() => incoming.value &&
  levels.indexOf(incoming.value.mode) < levels.indexOf(props.policy.mode))
const risk = computed(() => !!(totals.value?.allow || totals.value?.warn || weaker.value))
const warnings = computed(() => Object.entries(incoming.value?.actions ?? {})
  .filter(([, action]) => action === 'warn').map(([kind]) => kind))
const locked = computed(() => !!props.disabled || busy.value)
const editing = computed(() => !!incoming.value || busy.value)
watch(editing, pending => emit('editing', pending), { flush: 'sync' })
let version = 0

function reset() {
  version++
  incoming.value = null
  approved.value = false
  error.value = undefined
  status.value = undefined
  busy.value = false
}
function open(next: typeof section.value) {
  reset()
  section.value = next
}
function close() { open(null) }
watch([() => props.policy, () => props.kinds, () => props.disabled], () => {
  if (section.value || props.disabled || status.value !== 'loaded') close()
}, { deep: true })
onDeactivated(close)
onBeforeUnmount(close)

function read(text: string) {
  try { incoming.value = importPolicy(text, props.kinds) }
  catch (cause) { error.value = cause instanceof TransferError ? cause.code : 'invalid' }
}
function clearInput(event: Event) {
  const input = event.target as HTMLTextAreaElement
  input.value = ''
}
function paste(event: ClipboardEvent) {
  if (locked.value) return
  reset()
  read(event.clipboardData?.getData('text/plain') ?? '')
}
async function loadFile(event: Event) {
  const input = event.target as HTMLInputElement
  const selected = input.files?.[0]
  input.value = ''
  if (!selected || locked.value) return
  reset()
  if (selected.size > maxTransferBytes) {
    error.value = 'tooLarge'
    return
  }
  const ticket = version
  busy.value = true
  try {
    const buffer = await selected.arrayBuffer()
    if (version === ticket) read(new TextDecoder('utf-8', { fatal: true }).decode(buffer))
  } catch {
    if (version === ticket) error.value = 'readFailed'
  } finally {
    if (version === ticket) busy.value = false
  }
}
function apply() {
  if (locked.value || !incoming.value || (risk.value && !approved.value)) return
  const pending = incoming.value
  close()
  emit('apply', pending)
  status.value = 'loaded'
}
async function send(download: boolean) {
  if (locked.value || section.value !== 'export') return
  reset()
  const ticket = version
  busy.value = true
  try {
    const json = exportPolicy(props.policy, props.kinds)
    if (download) {
      const url = URL.createObjectURL(new Blob([json], { type: 'application/json' }))
      try {
        const link = document.createElement('a')
        link.href = url
        link.download = 'miraihub-xingchi-masking-v1.json'
        link.click()
        status.value = 'downloaded'
      } finally { setTimeout(() => URL.revokeObjectURL(url), 0) }
    } else {
      const copied = await copyText(json)
      if (ticket !== version) return
      if (copied) status.value = 'copied'
      else error.value = 'copyFailed'
    }
  } catch (cause) {
    if (ticket === version) error.value = cause instanceof TransferError ? cause.code : download ? 'downloadFailed' : 'copyFailed'
  } finally {
    if (ticket === version) busy.value = false
  }
}
</script>

<template>
  <section class="mp-xfer" :aria-label="label.title">
    <div class="mp-top">
      <h3>{{ label.title }}</h3>
      <div class="mp-buttons">
        <button type="button" :disabled="locked || !!incoming" :aria-expanded="section === 'import'" @click="open('import')">
          <Upload :size="14" aria-hidden="true" />{{ label.load }}
        </button>
        <button type="button" :disabled="locked || !!incoming" :aria-expanded="section === 'export'" @click="open('export')">
          <Download :size="14" aria-hidden="true" />{{ label.export }}
        </button>
      </div>
    </div>
    <p class="mp-export-warning">{{ label.caution }}</p>
    <p>{{ label.scope }}</p>
    <div v-if="section" class="mp-body" @keydown.esc.stop.prevent="close">
      <template v-if="section === 'import'">
        <p>{{ label.format }}</p>
        <div class="mp-buttons">
          <textarea
            rows="2" :aria-label="label.paste" :placeholder="label.paste" :disabled="locked" autocomplete="off"
            spellcheck="false" autocapitalize="off" autocorrect="off"
            @paste.prevent="paste" @beforeinput.prevent @drop.prevent @input="clearInput"
          />
          <input ref="file" type="file" hidden accept=".json,application/json" :disabled="locked" @change="loadFile" />
          <button type="button" :disabled="locked" @click="file?.click()">{{ busy ? label.reading : label.file }}</button>
        </div>
        <template v-if="incoming && totals">
          <div class="mp-summary" role="status">
            <b>{{ t(`privacy.${incoming.mode}`) }}</b>
            <span v-for="(n, key) in totals" :key="key">
              {{ label[key] }} <b>{{ n }}</b>
            </span>
          </div>
          <p v-if="warnings.length" class="mp-warning">{{ label.warn }} · {{ warnings.join(', ') }}</p>
          <p v-if="weaker" class="mp-warning">{{ label.weaker }}</p>
          <p>{{ label.explain }}</p>
          <label v-if="risk" class="mp-warning">
            <input v-model="approved" autocomplete="off" type="checkbox" :disabled="locked" />
            {{ label.confirm }}
          </label>
        </template>
      </template>
      <div class="mp-buttons">
        <button type="button" :disabled="disabled" @click="close">{{ label.cancel }}</button>
        <button
          v-if="section === 'import'" type="button" class="primary"
          :disabled="locked || !incoming || (risk && !approved)" @click="apply"
        >{{ label.replace }}</button>
        <template v-else>
          <button type="button" :disabled="locked" @click="send(false)">{{ label.copy }}</button>
          <button type="button" :disabled="locked" @click="send(true)">{{ label.download }}</button>
        </template>
      </div>
    </div>
    <p v-if="error" class="mp-error" role="alert">{{ label[error] }}</p>
    <p v-if="status" role="status">{{ label[status] }}</p>
  </section>
</template>

<style scoped>
.mp-xfer { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--sp-1); color: var(--fg);
  min-width: 0; font-size: var(--fs-small); line-height: 1.55; overflow-wrap: anywhere; }
.mp-top, .mp-buttons, .mp-summary { display: flex; align-items: center; gap: var(--sp-1) var(--sp-3); flex-wrap: wrap; }
.mp-top { justify-content: space-between; }
h3 { font-size: var(--fs-body); font-weight: 600; margin: 0; }
p { color: var(--fg-2); margin: 0; }
button { display: inline-flex; align-items: center; gap: var(--sp-1); min-height: 32px; padding: 0;
  border: none; color: var(--brand); font: inherit; background: none; cursor: pointer; }
button:enabled:hover { text-decoration: underline; }
button[aria-expanded=true] { font-weight: 600; }
.primary { padding: 0 var(--sp-3); border-radius: var(--r-ctl); background: var(--brand); color: var(--brand-fg); }
.mp-body { display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--sp-2); border-radius: var(--r-ctl);
  background: var(--surface-2); padding: var(--sp-3); margin-top: var(--sp-2); }
textarea { flex: 1 1 220px; min-width: 0; max-width: 100%; width: 100%; padding: var(--sp-2); resize: vertical;
  color: var(--fg); border: 1px solid var(--border-strong); border-radius: var(--r-ctl); background: var(--surface); }
textarea::placeholder { color: var(--fg-2); }
.mp-warning { color: color-mix(in srgb, var(--warn) 55%, var(--fg)); }
label { display: flex; align-items: flex-start; gap: var(--sp-2); cursor: pointer; }
label input { accent-color: var(--brand); flex: none; height: 16px; width: 16px; margin: 2px 0 0; }
.mp-export-warning, .mp-error { color: var(--danger); }
:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
:disabled { opacity: .6; cursor: default; }
</style>
