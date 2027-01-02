<!-- Adapted from yetone/magpie e004e9c, plugins/redact/settings.js and redact.css (MIT). -->
<script setup lang="ts">
import { computed, nextTick, onMounted, ref, useId } from 'vue'
import { useRuleLabels } from './RulesLabels'

const text = defineModel<string>({ required: true })
const props = defineProps<{ shown: boolean; disabled?: boolean; hint: string }>()
const emit = defineEmits<{ apply: [] }>()
const label = useRuleLabels()
const id = useId()
const area = ref<HTMLTextAreaElement>()
// Do not rely on -webkit-text-security. Keep imported text out of the DOM
// until Show is chosen, preserving newlines and selection offsets.
const conceal = (value: string) => value.replace(/[^\n]/g, '•')
const display = computed(() => props.shown ? text.value : conceal(text.value))
onMounted(() => area.value?.focus())

function paste(event: ClipboardEvent) {
  if (!event.clipboardData || props.disabled) return
  event.preventDefault()
  const input = event.target as HTMLTextAreaElement
  const inserted = event.clipboardData.getData('text/plain').replace(/\r\n?/g, '\n')
  const start = input.selectionStart
  text.value = text.value.slice(0, start) + inserted + text.value.slice(input.selectionEnd)
  const cursor = start + inserted.length
  void nextTick(() => area.value?.setSelectionRange(cursor, cursor))
}

function update(event: Event) {
  if (props.disabled) return
  const input = event.target as HTMLTextAreaElement
  const typed = input.value
  if (props.shown) {
    text.value = typed
    return
  }
  const original = display.value
  const end = input.selectionEnd
  let start = 0
  while (start < end && original[start] === typed[start]) start++
  const next = text.value.slice(0, start) + typed.slice(start, end) + text.value.slice(original.length - (typed.length - end))
  text.value = next
  input.value = conceal(next)
  input.setSelectionRange(end, end)
}
</script>

<template>
  <div class="mp-paste">
    <p :id="id">{{ hint }}</p>
    <textarea
      ref="area" :value="display" rows="4" :aria-label="label.bulk" :aria-describedby="id"
      autocomplete="off" spellcheck="false" autocapitalize="off" autocorrect="off" :disabled="disabled"
      @input="update" @paste="paste" @keydown.ctrl.enter.prevent="emit('apply')" @keydown.meta.enter.prevent="emit('apply')"
    />
  </div>
</template>

<style scoped>
.mp-paste { flex-basis: 100%; min-width: 0; }
p { color: var(--fg-2); margin: 0 0 var(--sp-1); }
textarea {
  display: block; padding: var(--sp-2); width: 100%; min-height: 84px; resize: vertical;
  border: 1px solid var(--border-strong); border-radius: var(--r-ctl);
  color: var(--fg); background: var(--surface); font: inherit;
}
</style>
