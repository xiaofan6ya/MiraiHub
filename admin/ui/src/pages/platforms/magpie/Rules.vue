<!-- Adapted from yetone/magpie e004e9c, plugins/redact/settings.js and redact.css (MIT). -->
<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, watch } from 'vue'
import type { MagpieOptions, MagpieRule } from '@/api/magpie'
import RulesList from './RulesList.vue'
import { useRuleLabels } from './RulesLabels'
import type { Entry, ListName } from './RulesData'

const options = defineModel<MagpieOptions>({ required: true })
const props = defineProps<{ disabled?: boolean }>()
const emit = defineEmits<{ editing: [pending: boolean] }>()
const label = useRuleLabels()
const lists = ['words', 'allow', 'rules'] as const
const flags = ['words_any_case', 'words_whole', 'shape'] as const
const editing = reactive({ words: false, allow: false, rules: false })
const pending = computed(() => Object.values(editing).some(Boolean))
watch(pending, active => emit('editing', active))
onBeforeUnmount(() => { if (pending.value) emit('editing', false) })

function replace(field: ListName, entries: Entry[]) {
  if (props.disabled) return
  options.value = field === 'rules'
    ? { ...options.value, rules: entries as MagpieRule[] }
    : { ...options.value, [field]: entries as string[] }
}

function setFlag(field: typeof flags[number], event: Event) {
  if (props.disabled) return
  options.value = { ...options.value, [field]: (event.target as HTMLInputElement).checked }
}
</script>

<template>
  <div class="mp-rules">
    <template v-for="field in lists" :key="field">
      <RulesList
        :field="field" :entries="options[field]" :disabled="disabled"
        @replace="replace(field, $event)" @editing="editing[field] = $event"
      />
      <div v-if="field === 'words'" class="mp-flags">
        <label v-for="flag in flags" :key="flag">
          <input
            type="checkbox" :checked="options[flag]" :data-flag="flag" :disabled="disabled"
            autocomplete="off" @change="setFlag(flag, $event)"
          />
          <span>
            <b>{{ label[flag] }}</b>
            <span>{{ label[`${flag}Hint`] }}</span>
          </span>
        </label>
      </div>
    </template>
  </div>
</template>

<style scoped>
.mp-rules {
  container-type: inline-size; display: grid; grid-template-columns: minmax(0, 1fr); min-width: 0;
  color: var(--fg); font-size: var(--fs-small); line-height: 1.55; overflow-wrap: anywhere;
}
.mp-flags { display: flex; flex-wrap: wrap; gap: var(--sp-3) var(--sp-5); padding: var(--sp-1) 0 var(--sp-4); }
.mp-flags label { display: flex; gap: var(--sp-2); flex: 1 1 150px; align-items: start; cursor: pointer; }
.mp-flags label:last-child { flex: 2 1 240px; }
.mp-flags input { width: 16px; height: 16px; margin: 2px 0 0; accent-color: var(--brand); flex: none; }
.mp-flags b { display: block; font-weight: 600; font-size: var(--fs-h3); }
.mp-flags span span { display: block; margin-top: 2px; color: var(--fg-2); }
.mp-rules :deep(:focus-visible) { outline: 2px solid var(--brand); outline-offset: 2px; }
.mp-rules :deep(:disabled) { opacity: .6; cursor: default; }
</style>
