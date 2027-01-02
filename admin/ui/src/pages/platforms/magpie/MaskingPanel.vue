<!-- MiraiHub integration of the text masking views from yetone/magpie (MIT). -->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ArrowLeft, Check, CircleAlert, ShieldCheck } from 'lucide-vue-next'
import { Btn } from '@/components'
import { useI18n } from '@/i18n'
import { usePanelSettings } from './usePanelSettings'
import Actions from './Actions.vue'
import Rules from './Rules.vue'
import Transfer from './Transfer.vue'
import TryText from './TryText.vue'
import Insights from './Insights.vue'

const emit = defineEmits<{ leave: [dismiss: boolean] }>()
const { t } = useI18n()
const tabs = ['history', 'actions', 'rules', 'trial', 'transfer'] as const
type Tab = typeof tabs[number]
const tab = ref<Tab>('history')
const {
  labels, draft, original, levels, version, editing, importing, loading, saving, busy, saved,
  message, dirty, incomplete, canSave, load, save, leave, reset, apply,
} = usePanelSettings(dismiss => emit('leave', dismiss))
const live = computed(() => original.value?.master && original.value.enabled)
const status = computed(() => !original.value?.master ? labels.value.paused :
  live.value ? labels.value.live + ' · ' + t(`privacy.${original.value!.mode}`) : labels.value.off)
const unsafe = typeof window !== 'undefined' && window.isSecureContext === false
const lock = computed(() => busy.value || importing.value)
const notice = ref<HTMLElement>()
watch(notice, element => {
  if (!element) return
  element.focus({ preventScroll: true })
  element.scrollIntoView?.({ block: 'nearest' })
}, { flush: 'post' })
defineExpose({ leave })
</script>

<template>
  <section class="mp-panel" :aria-busy="loading || saving">
    <div class="mp-topline">
      <button class="mp-back" type="button" data-mp="back" :disabled="saving" @click="leave(false)">
        <ArrowLeft :size="15" aria-hidden="true" />{{ labels.back }}
      </button>
      <strong>{{ labels.title }}</strong>
      <span v-if="original" class="mp-status" :class="{ live }">
        <ShieldCheck v-if="live" :size="14" aria-hidden="true" />{{ status }}
      </span>
    </div>
    <p v-if="unsafe" class="mp-caution">{{ labels.insecure }}</p>
    <p v-if="loading" role="status">{{ t('privacy.loading') }}</p>
    <div v-if="message" ref="notice" class="mp-alert" role="alert" tabindex="-1">
      <CircleAlert :size="16" aria-hidden="true" />
      <span>{{ labels[message] }}</span>
      <Btn data-mp="reload" size="sm" :disabled="busy" @click="load">{{ labels.reload }}</Btn>
    </div>

    <template v-if="draft && original">
      <div class="mp-toolbar">
        <div class="mp-tabs" role="group" :aria-label="labels.nav">
          <button v-for="id in tabs" :key="id" type="button" :data-mp="id" :aria-pressed="tab === id"
            @click="tab = id">{{ labels[id] }}</button>
        </div>
        <div class="mp-buttons">
          <span role="status" class="mp-save-state">
            <template v-if="saving">{{ labels.saving }}</template>
            <template v-else-if="dirty">{{ labels.pending }}</template>
            <template v-else-if="saved"><Check :size="14" aria-hidden="true" />{{ labels.saved }}</template>
          </span>
          <Btn v-if="dirty && !message" size="sm" data-mp="reset" :disabled="busy" @click="reset">
            {{ labels.reset }}
          </Btn>
          <Btn size="sm" data-mp="save" variant="primary" :loading="saving" :disabled="!canSave" @click="save">
            {{ labels.save }}
          </Btn>
        </div>
      </div>
      <p v-if="incomplete" role="status" class="mp-caution">{{ importing ? labels.importing : labels.edit }}</p>
      <p v-if="!draft.master" class="mp-caution">{{ labels.master }}</p>
      <p v-else-if="!draft.enabled" class="mp-caution">{{ original.enabled ? labels.disabled : labels.currentOff }}</p>

      <Insights v-if="tab === 'history'" :enabled="!!live" @configure="tab = 'actions'" @try-sample="tab = 'trial'" />
      <div v-if="tab === 'actions'" class="mp-setting">
        <div class="mp-controls">
          <button type="button" class="mp-enable" role="switch" :aria-checked="draft.enabled" data-mp="enabled"
            :disabled="lock" @click="draft.enabled = !draft.enabled">
            <span aria-hidden="true" />{{ labels.enabled }}
          </button>
          <label>
            {{ labels.mode }}
            <select v-model="draft.mode" data-mp="mode" :disabled="lock">
              <option v-for="level in levels" :key="level" :value="level">{{ t(`privacy.${level}`) }}</option>
            </select>
          </label>
        </div>
        <p>{{ labels.levelInfo }}</p>
      </div>
      <Actions v-if="tab === 'actions'" v-model="draft.actions" :kinds="draft.kinds" :mode="draft.mode" :disabled="lock" />
      <Rules v-show="tab === 'rules'" :key="'rules' + version" v-model="draft.options"
        :disabled="lock || tab !== 'rules'" @editing="editing = $event" />
      <TryText v-if="tab === 'trial'" :policy="draft" :disabled="busy || incomplete" />
      <!-- A discard dialog only pauses interaction. Disabling Transfer also clears its pending preview. -->
      <Transfer v-show="tab === 'transfer'" :key="'transfer' + version" :policy="draft" :kinds="draft.kinds"
        :inert="busy" :disabled="saving || loading || editing" @editing="importing = $event" @apply="apply" />
      <p v-if="tab !== 'history'" class="mp-scope">{{ labels.scope }}</p>
    </template>
  </section>
</template>

<style scoped>
.mp-panel {
  min-width: 0; display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--sp-4); color: var(--fg);
  font-size: var(--fs-small); line-height: 1.55; overflow-wrap: anywhere; container-type: inline-size;
}
.mp-panel p { margin: 0; }
.mp-topline, .mp-back, .mp-status, .mp-toolbar, .mp-tabs, .mp-buttons, .mp-save-state,
.mp-alert, .mp-controls, .mp-controls label, .mp-enable { display: flex; align-items: center; gap: var(--sp-2); }
.mp-topline, .mp-toolbar, .mp-tabs, .mp-buttons, .mp-controls, .mp-controls label { flex-wrap: wrap; }
.mp-topline strong { padding-left: 12px; margin-left: 4px; border-left: 1px solid var(--border); font-size: var(--fs-h3); }
.mp-back, .mp-tabs button, .mp-enable {
  background: none; border: 0; cursor: pointer; min-height: 32px; font: inherit;
  padding: 0; color: var(--fg-2); font-weight: 500;
}
.mp-back, .mp-status.live, .mp-save-state { color: var(--brand); }
.mp-back:hover { text-decoration: underline; }
.mp-status { color: var(--fg-2); margin-left: auto; }
.mp-toolbar {
  background: var(--surface); position: sticky; top: 0; z-index: 2; justify-content: space-between;
  padding: 6px 0 10px; border-bottom: 1px solid var(--border); margin-top: -6px;
}
.mp-tabs { gap: 4px; }
.mp-tabs button { border-radius: var(--r-ctl); padding: 4px 11px; }
.mp-tabs button:hover { background: var(--surface-2); color: var(--fg); }
.mp-tabs button[aria-pressed=true] {
  font-weight: 600; background: color-mix(in srgb, var(--brand) 10%, var(--surface)); color: var(--brand);
}
.mp-buttons { margin-left: auto; justify-content: end; }
.mp-save-state { font-size: var(--fs-small); gap: 4px; }
.mp-caution, .mp-alert { color: color-mix(in srgb, var(--warn) 68%, var(--fg)); }
.mp-alert { background: var(--surface-2); padding: var(--sp-3); border-radius: var(--r-ctl); flex-wrap: wrap; }
.mp-alert span { flex: 1 1 200px; }
.mp-setting { background: var(--surface-2); border-radius: var(--r-ctl); padding: var(--sp-3) var(--sp-4); }
.mp-scope, .mp-setting p { color: var(--fg-2); }
.mp-setting p { margin-top: var(--sp-2); }
.mp-controls { justify-content: space-between; }
.mp-controls select {
  background: var(--surface); border: 1px solid var(--border-strong); color: var(--fg); min-height: 32px;
  font: inherit; min-width: 108px; padding: 2px 8px; border-radius: var(--r-ctl);
}
.mp-enable { color: var(--fg); font-weight: 600; }
.mp-enable span { display: flex; width: 36px; border-radius: 11px; padding: 3px; background: var(--fg-muted); }
.mp-enable span::after { content: ''; width: 15px; height: 15px; border-radius: 50%; background: white; }
.mp-enable[aria-checked=true] span { background: var(--brand); justify-content: flex-end; }
.mp-panel :focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.mp-panel :disabled { cursor: default; }
@container (max-width: 560px) {
  .mp-toolbar { position: static; }
  .mp-tabs { width: 100%; }
  .mp-tabs button { padding: 4px 7px; }
  .mp-controls label { justify-content: space-between; }
  .mp-status { margin-left: 0; }
  .mp-save-state { font-size: 12px; }
}
</style>
