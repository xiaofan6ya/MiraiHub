<!-- Adapted from yetone/magpie e004e9c, plugins/redact/settings.js and redact.css (MIT). -->
<script setup lang="ts">
import { computed, nextTick, onDeactivated, ref, watch } from 'vue'
import { Eye, EyeOff } from 'lucide-vue-next'
import { copyText } from '@/composables/useCopy'
import { useRuleLabels } from './RulesLabels'
import { asRule, entryText, prepare, serialize, type Entry, type ListName, type PatternType } from './RulesData'
import RulesPaste from './RulesPaste.vue'

const props = defineProps<{ field: ListName; entries: Entry[]; disabled?: boolean }>()
const emit = defineEmits<{ replace: [entries: Entry[]]; editing: [pending: boolean] }>()
const label = useRuleLabels()
const rules = computed(() => props.field === 'rules')
const shown = ref(false)
const edit = ref(-1)
const by = ref<PatternType>('prefix')
const kind = ref('')
const pattern = ref('')
const bulk = ref<string | null>(null)
const focused = ref<HTMLInputElement>()
const feedback = ref<'copied' | 'copyFailed' | ''>('')
const active = computed(() => edit.value !== -1 || !!(kind.value || pattern.value || bulk.value))
const result = computed(() => {
  if (!active.value) return { items: [] }
  const input = bulk.value !== null ? { bulk: bulk.value }
    : rules.value ? asRule(kind.value, by.value, pattern.value)
    : edit.value < 0 ? { bulk: pattern.value } : pattern.value
  return prepare(props.entries, rules.value, input, by.value, edit.value)
})
watch(active, value => emit('editing', value))
watch([pattern, kind, bulk], () => { feedback.value = '' })
watch(() => props.disabled, disabled => { if (disabled) shown.value = false })
onDeactivated(() => { shown.value = false })

function reset() {
  kind.value = ''
  pattern.value = ''
  edit.value = -1
  bulk.value = null
  feedback.value = ''
}
function start(index: number) {
  if (props.disabled || active.value) return
  const entry = props.entries[index]
  reset()
  edit.value = index
  if (typeof entry !== 'string') {
    kind.value = entry.kind
    by.value = entry.prefix ? 'prefix' : 'regex'
  }
  pattern.value = entryText(entry)
  void nextTick(() => focused.value?.focus())
}
function remove(index: number) {
  if (props.disabled || active.value) return
  reset()
  emit('replace', props.entries.filter((_, i) => i !== index))
}
function apply() {
  if (props.disabled || !result.value.items.length) return
  const next = [...props.entries]
  if (edit.value >= 0) next.splice(edit.value, 1, ...result.value.items)
  else next.push(...result.value.items)
  emit('replace', next)
  reset()
}
async function copy() {
  if (props.disabled || !props.entries.length) return
  feedback.value = await copyText(serialize(props.entries, rules.value)) ? 'copied' : 'copyFailed'
}
function enter(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Escape') {
    event.preventDefault()
    reset()
  } else if (event.key === 'Enter') {
    event.preventDefault()
    apply()
  }
}
function pasteLines(event: ClipboardEvent) {
  if (props.disabled || rules.value) return
  const text = event.clipboardData?.getData('text/plain')
  if (!text || !/[,，\r\n]/.test(text)) return
  event.preventDefault()
  const input = event.target as HTMLInputElement
  const start = input.selectionStart ?? pattern.value.length
  const end = input.selectionEnd ?? start
  bulk.value = pattern.value.slice(0, start) + text.replace(/\r\n?/g, '\n') + pattern.value.slice(end)
  pattern.value = ''
}
</script>

<template>
  <fieldset class="mp-list" :data-list="field" :disabled="disabled" :aria-label="label[field]">
    <div class="mp-head">
      <h3>{{ label[field] }} <span>{{ entries.length }} / {{ rules ? 32 : 128 }}</span></h3>
      <div class="mp-actions">
        <button type="button" :aria-pressed="shown" @click="shown = !shown">
          <component :is="shown ? EyeOff : Eye" :size="14" aria-hidden="true" />{{ shown ? label.hide : label.show }}
        </button>
        <button type="button" :disabled="active || bulk !== null" @click="reset(); bulk = ''">{{ label.import }}</button>
        <button type="button" :disabled="!entries.length" @click="copy">{{ rules ? label.export : label.copy }}</button>
      </div>
    </div>
    <p :class="{ caution: field === 'allow' }">{{ label[`${field}Hint`] }}</p>
    <p v-if="field === 'allow' && entries.some(entry => entryText(entry).includes('*'))">{{ label.allowMore }}</p>
    <p v-if="feedback" role="status">{{ label[feedback] }}</p>
    <ol v-if="entries.length" :aria-label="label[field]">
      <li v-for="(entry, index) in entries" :key="index" :class="{ editing: edit === index }">
        <span class="mp-index">{{ index + 1 }}</span>
        <span v-if="typeof entry !== 'string'" class="mp-by">{{ entry.prefix ? label.prefix : label.regex }}</span>
        <span v-if="!shown" class="mp-content" aria-hidden="true">••••••••</span>
        <span v-else class="mp-content" dir="auto">
          <b v-if="typeof entry !== 'string'">{{ entry.kind }} · </b>{{ entryText(entry) }}
        </span>
        <button
          type="button" :disabled="active" :aria-label="label.edit + ' ' + label[field] + ' ' + (index + 1)"
          @click="start(index)"
        >{{ label.edit }}</button>
        <button
          type="button" class="mp-remove" :disabled="active" :aria-label="label.remove + ' ' + label[field] + ' ' + (index + 1)"
          @click="remove(index)"
        >{{ label.remove }}</button>
      </li>
    </ol>
    <div class="mp-edit" @keydown.esc.stop.prevent="reset">
      <template v-if="rules">
        <input
          v-if="bulk === null" v-model="kind" data-kind :type="shown ? 'text' : 'password'" :placeholder="label.kind"
          :aria-label="label.kind" autocomplete="off" spellcheck="false" autocorrect="off" autocapitalize="off"
          @keydown.stop="enter"
        />
        <select v-model="by" :aria-label="label.method" autocomplete="off">
          <option value="prefix">{{ label.prefix }}</option><option value="regex">{{ label.regex }}</option>
        </select>
      </template>
      <input
        v-if="bulk === null" ref="focused" v-model="pattern" data-pattern :type="shown ? 'text' : 'password'"
        :placeholder="rules ? label[by] : label.value" :aria-label="rules ? label[by] : label.value"
        autocomplete="off" spellcheck="false" autocorrect="off" autocapitalize="off" @keydown.stop="enter" @paste="pasteLines"
      />
      <RulesPaste
        v-else v-model="bulk" :shown="shown" :hint="rules ? label.rulePaste : label.wordPaste"
        :disabled="disabled" @apply="apply"
      />
      <ol v-if="bulk !== null && rules && shown && result.items.length" class="mp-preview">
        <li v-for="(entry, index) in result.items" :key="index">
          <template v-if="typeof entry !== 'string'">
            <b>{{ entry.kind }}</b><span>{{ entry.prefix ? label.prefix : label.regex }}</span>
            <code class="mp-content">{{ entryText(entry) }}</code>
          </template>
        </li>
      </ol>
      <span v-if="bulk !== null && !result.issue">{{ label.count }} · {{ result.items.length }}</span>
      <button v-if="active || bulk !== null" type="button" @click="reset">{{ label.cancel }}</button>
      <button type="button" class="mp-add" :disabled="!result.items.length" @click="apply">
        {{ bulk !== null ? label.append : edit >= 0 ? label.apply : label.add }}
      </button>
    </div>
    <p v-if="rules && bulk === null">{{ label.kindHint }}</p>
    <p v-if="rules">{{ by === 'prefix' ? label.prefixHint : label.regexHint }}</p>
    <p v-if="result.issue" class="mp-error" role="alert">{{ label[result.issue] }}</p>
    <p v-if="active" class="caution" role="status">{{ label.pending }}</p>
  </fieldset>
</template>

<style scoped>
.mp-list {
  min-width: 0; margin: 0; padding: var(--sp-4) 0; border: 0; border-top: 1px solid var(--border);
}
.mp-list:first-child { padding-top: 0; border: 0; }
.mp-head, .mp-actions, .mp-edit, li { display: flex; gap: var(--sp-2); align-items: center; }
.mp-head, .mp-actions, .mp-edit { flex-wrap: wrap; }
.mp-head { justify-content: space-between; gap: var(--sp-1) var(--sp-3); }
h3 { font-size: var(--fs-body); font-weight: 600; margin: 0; }
h3 span, .mp-index { font-size: var(--fs-small); font-weight: 400; color: var(--fg-muted); font-variant-numeric: tabular-nums; }
h3 span { margin-inline-start: var(--sp-1); }
p { margin: var(--sp-1) 0 0; color: var(--fg-2); }
.caution { color: color-mix(in srgb, var(--warn) 55%, var(--fg)); }
.mp-error, .mp-remove { color: var(--danger); }
button {
  display: inline-flex; align-items: center; justify-content: center; gap: var(--sp-1); padding: 0 var(--sp-1);
  min-height: 32px; border: none; color: var(--brand); background: none; cursor: pointer;
}
button:enabled:hover { text-decoration: underline; }
ol {
  padding: 0; margin: var(--sp-2) 0 0; list-style: none; max-height: 190px; overflow: auto;
  border: 1px solid var(--border); border-radius: var(--r-ctl);
}
.mp-preview { flex-basis: 100%; min-width: 0; margin-top: 0; }
li { padding: 2px var(--sp-2); }
li + li { border-top: 1px solid var(--border); }
li.editing { background: var(--surface-2); }
.mp-index { min-width: 2ch; text-align: end; }
.mp-by { color: var(--fg-2); }
.mp-content { flex: 1; min-width: 0; white-space: pre-wrap; font-family: var(--font-mono); }
.mp-content[aria-hidden] { white-space: nowrap; overflow: hidden; }
.mp-edit { margin-top: var(--sp-2); }
input, select {
  min-width: 0; max-width: 100%; min-height: 32px; padding: 0 var(--sp-2); font: inherit;
  color: var(--fg); border: 1px solid var(--border-strong); border-radius: var(--r-ctl); background: var(--surface);
}
input[data-pattern] { flex: 1 1 180px; }
input[data-kind] { flex: 0 1 150px; }
.mp-add { border: 1px solid var(--border-strong); padding: 0 var(--sp-3); border-radius: var(--r-ctl); }
@container (max-width: 500px) {
  .mp-actions { justify-content: space-between; width: 100%; gap: var(--sp-1); }
  .mp-edit input[data-kind] { flex: 1 1 46%; }
  .mp-edit input[data-pattern] { flex-basis: 100%; }
  li { gap: var(--sp-1); }
}
</style>
