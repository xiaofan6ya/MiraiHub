<script setup lang="ts">
import { computed, defineAsyncComponent, onScopeDispose, ref, watch } from 'vue'
import { ChevronDown, ChevronRight, ShieldCheck, ShieldOff, SlidersHorizontal } from 'lucide-vue-next'
import { useMediaQuery } from '@/components/_internal/media'
import { Btn, DetailDrawer } from '@/components'
import { useConfirm } from '@/composables'
import { ApiError } from '@/api/http'
import { useI18n, type MessageKey } from '@/i18n'
import {
  disablePlugin, enablePlugin, getPrivacy, previewPrivacy, savePrivacy,
  type PrivacyActions, type PrivacyMode, type PrivacySample, type PrivacyState, type PrivacyTarget,
} from '@/api/plugins'

const props = defineProps<{ show: boolean }>()
const emit = defineEmits<{ (event: 'update:show', value: boolean): void }>()
const { t, locale } = useI18n()
const MaskingPanel = defineAsyncComponent(() => import('./magpie/MaskingPanel.vue'))
const panel = ref<{ leave: (dismiss: boolean) => Promise<void> }>()
const detailed = ref(false)
const narrow = useMediaQuery('(max-width: 919px)')
const panelTitle = computed(() => locale.value === 'zh-CN' ? 'Magpie 脱敏面板' : 'Magpie masking')
function openPanel() {
  if (saving.value) return
  hideSample()
  detailed.value = true
}
function closePanel(dismiss: boolean) {
  detailed.value = false
  if (dismiss) emit('update:show', false)
  else void read()
}
function dismissDrawer(value: boolean) {
  if (saving.value || value) return
  if (detailed.value && panel.value) void panel.value.leave(true)
  else closePanel(true)
}
const confirm = useConfirm()
const state = ref<PrivacyState | null>(null)
const loading = ref(false)
const saving = ref(false)
const error = ref<'loadFailed' | 'saveFailed' | null>(null)
const saved = ref(false)
const maskConflict = ref(false)
const search = ref('')
const active = computed(() => state.value?.platforms.filter(p => p.enabled).length ?? 0)
const visible = computed(() => {
  const query = search.value.toLowerCase().trim()
  return state.value?.platforms.filter(item => (item.label + ' ' + item.platform).toLowerCase().includes(query)) ?? []
})
const modes: PrivacyMode[] = ['off', 'normal', 'strict']
let reading: AbortController | null = null

const expanded = ref(false)
const kindSearch = ref('')
const magpie = computed(() => state.value?.platforms.find(isMagpie))
const warnCount = computed(() => Object.values(magpie.value?.actions ?? {}).filter(a => a === 'warn').length)
// These are Magpie's built-in detection levels. Only expose kinds offered by this gateway.
const commonKinds = ['API_KEY', 'TOKEN', 'PASSWORD', 'PRIVATE_KEY', 'SECRET']
const personalKinds = new Set(['EMAIL', 'PHONE', 'ID_CARD', 'BANK_CARD', 'SSN', 'PASSPORT', 'IBAN', 'BIRTHDAY', 'MAC', 'SERIAL'])
const strictKinds = new Set(['USCC', 'USERNAME', 'HOSTNAME', 'IP', 'BUCKET'])
const groups = computed(() => {
  const query = kindSearch.value.trim().toLowerCase()
  const kinds = (magpie.value?.kinds ?? []).filter(k => (kindName(k) + ' ' + k).toLowerCase().includes(query))
  const byLevel: Record<PrivacyMode, string[]> = {
    off: commonKinds.filter(k => kinds.includes(k)),
    normal: [],
    strict: [],
  }
  for (const kind of kinds) {
    if (commonKinds.includes(kind)) continue
    byLevel[strictKinds.has(kind) ? 'strict' : personalKinds.has(kind) ? 'normal' : 'off'].push(kind)
  }
  return modes.map(level => ({ level, kinds: byLevel[level] })).filter(group => group.kinds.length)
})

function kindName(kind: string) {
  const key = `privacy.kind.${kind}` as MessageKey
  const name = t(key)
  return name === key ? kind : name
}

function isMagpie(item: PrivacyTarget) {
  return item.platform === 'xingchi' && item.engine === 'magpie'
}

function validPolicy({ kinds, actions }: PrivacyTarget) {
  return Array.isArray(kinds) && kinds.length > 0 && new Set(kinds).size === kinds.length &&
    kinds.every(k => typeof k === 'string' && /^[A-Z][A-Z0-9_]*$/.test(k)) &&
    !!actions && typeof actions === 'object' && !Array.isArray(actions) &&
    Object.entries(actions).every(([kind, action]) => kinds.includes(kind) && (action === 'warn' || action === 'block'))
}

function validTarget(item: PrivacyTarget) {
  if (typeof item?.platform !== 'string' || !item.platform.trim() || typeof item.label !== 'string' ||
      typeof item.enabled !== 'boolean' || !modes.includes(item.mode)) return false
  if (isMagpie(item)) return validPolicy(item) && (item.panel === undefined || typeof item.panel === 'boolean')
  return item.engine === undefined && item.panel !== true
}

function validPreview(item: PrivacyTarget, sample: PrivacySample, mode: PrivacySample['mode']) {
  if (sample.platform !== item.platform || sample.mode !== mode ||
      typeof sample.before !== 'string' || typeof sample.after !== 'string') return false
  if (!isMagpie(item)) return !sample.engine && sample.credential_blocked === (mode !== 'debug')
  const expected = mode === 'debug' ? 'off' : item.actions?.PASSWORD ?? 'mask'
  return sample.engine === 'magpie' && sample.credential_action === expected &&
    sample.credential_blocked === (expected === 'block') && typeof sample.sample_blocked === 'boolean' &&
    typeof sample.tool_restored === 'boolean' && (!sample.tool_restored || expected === 'mask') &&
    (!sample.sample_blocked || mode !== 'debug')
}

const sampleId = ref('')
const sample = ref<PrivacySample | null>(null)
const sampleError = ref(false)
let sampling: AbortController | null = null

function hideSample() {
  sampling?.abort()
  sampling = null
  sampleId.value = ''
  sample.value = null
  sampleError.value = false
}

async function toggleSample(item: PrivacyTarget) {
  const close = item.platform === sampleId.value
  hideSample()
  if (close || saving.value || !state.value) return
  const request = new AbortController()
  sampling = request
  sampleId.value = item.platform
  const expected = state.value.enabled && item.enabled ? item.mode : 'debug'
  try {
    const result = await previewPrivacy(item.platform, request.signal)
    if (sampling !== request) return
    if (!validPreview(item, result, expected)) throw new Error('invalid preview')
    sample.value = result
  } catch {
    if (sampling === request) sampleError.value = true
  } finally {
    if (sampling === request) sampling = null
  }
}

watch(search, hideSample)

async function read() {
  hideSample()
  expanded.value = false
  kindSearch.value = ''
  reading?.abort()
  const request = new AbortController()
  reading = request
  loading.value = true
  maskConflict.value = false
  saved.value = false
  error.value = null
  try {
    const result = await getPrivacy(request.signal)
    if (reading !== request) return
    if (typeof result?.enabled !== 'boolean' || !Array.isArray(result.platforms) ||
      result.platforms.some(p => !validTarget(p)) ||
      new Set(result.platforms.map(p => p.platform)).size !== result.platforms.length) {
      throw new Error('invalid settings')
    }
    state.value = result
  } catch {
    if (reading === request) error.value = 'loadFailed'
  } finally {
    if (reading === request) {
      reading = null
      loading.value = false
    }
  }
}

function clear() {
  hideSample()
  reading?.abort()
  reading = null
  state.value = null
}
onScopeDispose(clear)

watch(() => props.show, show => {
  detailed.value = false
  if (show) {
    search.value = ''
    void read()
  } else clear()
}, { immediate: true })

async function update(enabled: boolean, item?: PrivacyTarget, mode: PrivacyMode = 'normal', actions?: PrivacyActions) {
  const config = state.value
  if (!config || saving.value) return
  saving.value = true
  saved.value = false
  try {
    const warn = actions && Object.keys(actions).find(k => actions[k] === 'warn' && item?.actions?.[k] !== 'warn')
    if (warn) {
      const confirmed = await confirm({
        title: t('privacy.warnTitle', { name: kindName(warn) }),
        message: t('privacy.warnMessage'), okText: t('privacy.warnConfirm'), danger: true,
      })
      if (!confirmed) return
    } else if (!enabled) {
      const affectsXingchi = item
        ? item.platform === 'xingchi'
        : config.platforms.some(p => p.platform === 'xingchi' && p.enabled)
      const confirmed = await confirm({
        title: item ? t('privacy.confirmOne', { name: item.label }) : t('privacy.confirmAll'),
        message: t(affectsXingchi ? (magpie.value ? 'privacy.warningMagpie' : 'privacy.warningXingchi') : 'privacy.warning'),
        okText: t('privacy.confirm'), danger: true,
      })
      if (!confirmed) return
    }
    if (state.value !== config) return
    hideSample()
    if (item) {
      const receipt = await savePrivacy(item.platform, enabled, mode, actions)
      if (!validTarget(receipt) || receipt.platform !== item.platform || receipt.enabled !== enabled ||
          receipt.mode !== mode || isMagpie(item) !== isMagpie(receipt) || receipt.panel !== item.panel) {
        throw new Error('invalid platform receipt')
      }
      if (actions && (Object.keys(actions).length !== Object.keys(receipt.actions ?? {}).length ||
          Object.keys(actions).some(kind => actions[kind] !== receipt.actions?.[kind]))) {
        throw new Error('unconfirmed category actions')
      }
      Object.assign(item, receipt)
    } else {
      const toggle = enabled ? enablePlugin : disablePlugin
      const receipt = await toggle('xingchi_privacy')
      if (receipt?.plugin?.enabled !== enabled || receipt.restart_required !== false) {
        throw new Error('invalid module receipt')
      }
      config.enabled = enabled
    }
    if (!item || item.platform === 'workbuddy') maskConflict.value = false
    saved.value = true
  } catch (cause) {
    if (cause instanceof ApiError && cause.status === 409 && enabled && (!item || item.platform === 'workbuddy')) {
      maskConflict.value = true
      if (!item) search.value = ''
    } else {
      error.value = 'saveFailed'
    }
  } finally {
    saving.value = false
  }
}

function setMode(item: PrivacyTarget, event: Event) {
  const control = event.target as HTMLSelectElement
  const mode = control.value as PrivacyMode
  control.value = item.mode
  if (modes.includes(mode)) void update(true, item, mode)
}

function setAction(item: PrivacyTarget, kind: string, event: Event) {
  const control = event.target as HTMLSelectElement
  const action = control.value
  control.value = item.actions?.[kind] ?? 'mask'
  if (action === control.value || !item.enabled || !isMagpie(item) || !item.kinds?.includes(kind)) return
  const actions = { ...item.actions }
  if (action === 'mask') delete actions[kind]
  else if (action === 'warn' || action === 'block') actions[kind] = action
  else return
  void update(item.enabled, item, item.mode, actions)
}
</script>

<template>
  <DetailDrawer
    :show="show" :title="detailed ? panelTitle : t('privacy.title')" :width="detailed && !narrow ? 900 : 600"
    @update:show="dismissDrawer"
  >
    <MaskingPanel v-if="detailed" ref="panel" @leave="closePanel" />
    <div v-else-if="error" class="op-feedback" role="alert">
      {{ t(`privacy.${error}`) }}
      <Btn size="sm" @click="read">{{ t('privacy.reload') }}</Btn>
    </div>
    <p v-else-if="loading" role="status">{{ t('privacy.loading') }}</p>
    <section v-else-if="state" class="op-panel" :aria-busy="saving">
      <div class="op-master">
        <component :is="state.enabled ? ShieldCheck : ShieldOff" :size="22" aria-hidden="true" />
        <div class="op-identity">
          <strong>{{ t('privacy.master') }}</strong>
          <span>{{ state.enabled ? t('privacy.active', { count: active, total: state.platforms.length }) : t('privacy.paused') }}</span>
        </div>
        <button
          type="button" role="switch" class="op-switch" :aria-label="t('privacy.master')"
          :aria-checked="state.enabled" :disabled="saving" @click="update(!state.enabled)"
        />
      </div>
      <p v-if="state.enabled && state.available === false" role="alert">{{ t('privacy.unavailable') }}</p>
      <p class="op-note">{{ t(magpie ? 'privacy.magpieSummary' : 'privacy.summary') }}</p>
      <div class="op-bar">
        <input v-model="search" type="search" class="op-filter" :placeholder="t('privacy.filter')" :aria-label="t('privacy.filter')" />
        <span class="op-saved" role="status">{{ saving ? t('privacy.saving') : saved ? t('privacy.saved') : '' }}</span>
      </div>
      <p v-if="!visible.length" class="op-note">{{ t('privacy.noMatch') }}</p>
      <ul v-else class="op-list">
        <li v-for="item in visible" :key="item.platform" class="op-entry">
          <div class="op-row">
            <div class="op-identity">
              <strong>{{ item.label }}</strong>
              <span>
                {{ item.platform }}<span v-if="!item.enabled" class="op-disabled"> · {{ t('privacy.disabled') }}</span>
              </span>
            </div>
            <button
              type="button" class="op-example" :disabled="saving" :aria-expanded="sampleId === item.platform"
              :aria-label="t('privacy.exampleLabel', { name: item.label })" @click="toggleSample(item)"
            >{{ t('privacy.example') }}</button>
            <select
              :value="item.mode" :aria-label="t('privacy.mode', { name: item.label })"
              :disabled="saving || !item.enabled" @change="setMode(item, $event)"
            >
              <option v-for="mode in modes" :key="mode" :value="mode">{{ t(`privacy.${mode}`) }}</option>
            </select>
            <button
              type="button" role="switch" class="op-switch" :aria-label="item.label" :aria-checked="item.enabled"
              :disabled="saving" @click="update(!item.enabled, item, item.mode)"
            />
          </div>
          <p v-if="item.platform === 'xingchi' && (!item.enabled || !state.enabled)" class="op-note op-warning">
            {{ t(isMagpie(item) ? 'privacy.magpieDisabled' : 'privacy.xingchiDisabled') }}
          </p>
          <div v-if="item.platform === 'workbuddy'" class="op-note op-warning">
            <p v-if="maskConflict" role="alert">{{ t('privacy.maskConflict') }}</p>
            <span v-else>{{ t('privacy.workbuddyMasking') }}</span>
            <button
              v-if="maskConflict && !item.enabled" type="button" class="op-example op-basic"
              :disabled="saving" @click="update(true, item, 'off')"
            >{{ t('privacy.enableBasic') }}</button>
          </div>
          <div v-if="sampleId === item.platform" class="op-sample" role="status">
            <template v-if="sampleError">
              {{ t('privacy.exampleFailed') }}
              <Btn size="sm" @click="read">{{ t('privacy.reload') }}</Btn>
            </template>
            <template v-else-if="sample">
              <span>{{ t('privacy.exampleHint') }}</span>
              <div>{{ t('privacy.before') }}<code>{{ sample.before }}</code></div>
              <strong v-if="sample.sample_blocked">{{ t('privacy.sampleBlocked') }}</strong>
              <div v-else>{{ t('privacy.after') }}<code>{{ sample.after }}</code></div>
              <template v-if="sample.engine === 'magpie' && sample.credential_action">
                <strong>{{ t(`privacy.credential.${sample.credential_action}`) }}</strong>
                <span v-if="sample.tool_restored">{{ t('privacy.toolRestored') }}</span>
              </template>
              <strong v-else>{{ t(sample.credential_blocked ? 'privacy.blockedExample' : 'privacy.passExample') }}</strong>
            </template>
            <span v-else>{{ t('privacy.loading') }}</span>
          </div>
          <button
            v-if="isMagpie(item) && item.panel === true" type="button" class="op-magpie" data-mp="open"
            :disabled="saving" @click="openPanel"
          >
            <SlidersHorizontal :size="16" aria-hidden="true" />{{ panelTitle }}
            <span>{{ locale === 'zh-CN' ? '记录、规则与试用' : 'History, rules and testing' }}</span>
            <ChevronRight :size="16" aria-hidden="true" />
          </button>
          <template v-else-if="isMagpie(item)">
            <button
              type="button" class="op-expand" :aria-expanded="expanded" :aria-controls="expanded ? 'op-kinds' : undefined"
              @click="expanded = !expanded"
            >
              <ChevronDown :size="16" aria-hidden="true" />
              {{ t('privacy.categories', { count: item.kinds?.length ?? 0 }) }}
              <span v-if="warnCount" class="op-caution">{{ t('privacy.warnCount', { count: warnCount }) }}</span>
            </button>
            <div v-if="expanded" id="op-kinds" class="op-kinds">
              <p class="op-note">{{ t('privacy.kindHint') }}</p>
              <p class="op-note op-caution">{{ t('privacy.warnHint') }}</p>
              <input
                v-model="kindSearch" class="op-filter" type="search"
                :placeholder="t('privacy.kindSearch')" :aria-label="t('privacy.kindSearch')"
              />
              <p v-if="!groups.length" class="op-note" role="status">{{ t('privacy.noKind') }}</p>
              <fieldset v-for="group in groups" :key="group.level">
                <legend>
                  {{ t(`privacy.level.${group.level}`) }}
                  <span v-if="modes.indexOf(item.mode) < modes.indexOf(group.level)">
                    · {{ t('privacy.inactive') }}
                  </span>
                </legend>
                <label v-for="kind in group.kinds" :key="kind" class="op-kind">
                  <span>{{ kindName(kind) }}</span>
                  <select
                    :value="item.actions?.[kind] ?? 'mask'" :data-kind="kind" :disabled="saving || !item.enabled"
                    :class="{ 'op-caution': item.actions?.[kind] === 'warn' }" @change="setAction(item, kind, $event)"
                  >
                    <option value="mask">{{ t('privacy.mask') }}</option>
                    <option value="warn">{{ t('privacy.warn') }}</option>
                    <option value="block">{{ t('privacy.block') }}</option>
                  </select>
                </label>
              </fieldset>
            </div>
          </template>
        </li>
      </ul>
      <p class="op-note">{{ t(magpie ? 'privacy.magpieScope' : 'privacy.scope') }}</p>
    </section>
  </DetailDrawer>
</template>

<style scoped>
/* Keep the idle status pill below this drawer. Live notifications still surface. */
:global(body:has(.n-drawer-container:not([style*="display: none"]) :is(.op-panel,.mp-panel)) .island-anchor.is-docked:not(:has(.has-notification))) {
  --island-layer: 900;
}
.op-panel { display: grid; gap: var(--sp-3); color: var(--fg); }
.op-master, .op-row, .op-bar, .op-feedback { display: flex; align-items: center; gap: var(--sp-3); }
.op-master { background: var(--surface-2); border-radius: var(--r-ctl); padding: var(--sp-4); }
.op-master > svg, .op-saved { color: var(--brand); }
.op-identity { display: grid; flex: 1; min-width: 0; gap: 3px; overflow-wrap: anywhere; }
.op-identity strong { font-size: var(--fs-body); font-weight: 600; }
.op-identity span, .op-note, .op-saved { font-size: var(--fs-small); line-height: 1.6; }
.op-identity span, .op-note { color: var(--fg-muted); }
.op-note { margin: 0; }
.op-disabled { white-space: nowrap; }
.op-warning { margin-bottom: var(--sp-3); color: var(--fg); }
.op-list { list-style: none; padding: 0; margin: 0; }
.op-entry { border-bottom: 1px solid var(--border); }
.op-row { padding: 11px 2px; }
.op-example {
  background: none; color: var(--brand); font-size: var(--fs-small); padding: 6px 2px;
  border: none; cursor: pointer; min-height: 32px; flex: none;
}
.op-example:hover, .op-example[aria-expanded=true] { text-decoration: underline; }
.op-sample {
  background: var(--surface-2); padding: var(--sp-3); border-radius: var(--r-ctl); margin-bottom: var(--sp-3);
  display: grid; gap: var(--sp-2); font-size: var(--fs-small); line-height: 1.55; overflow-wrap: anywhere;
}
.op-sample > span { color: var(--fg-muted); }
.op-sample code { margin-inline-start: var(--sp-2); white-space: normal; }
.op-sample strong { font-weight: 600; }
.op-bar { justify-content: space-between; }
.op-filter, .op-panel select {
  font: inherit; font-size: var(--fs-small); min-height: 32px; border: 1px solid var(--border-strong);
  background: var(--surface); color: var(--fg); padding: 0 9px; border-radius: var(--r-ctl);
}
.op-filter { width: min(65%, 260px); min-width: 0; }
.op-magpie {
  display: flex; align-items: center; gap: var(--sp-2); padding: 10px 12px; cursor: pointer;
  border: 1px solid var(--border); background: var(--surface-2); color: var(--brand);
  font-weight: 600; width: 100%; margin-bottom: var(--sp-3); font-size: var(--fs-small);
  border-radius: var(--r-ctl); text-align: left;
}
.op-magpie:hover { border-color: var(--brand); }
.op-magpie span { color: var(--fg-muted); font-weight: 400; margin-left: auto; }
.op-magpie svg { flex: none; }
.op-magpie svg:last-child { margin-left: auto; }
@media (max-width: 460px) { .op-magpie span { display: none; } }
.op-expand {
  display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; background: none; border: 0;
  padding: var(--sp-2) 0; margin-bottom: var(--sp-2); color: var(--brand); cursor: pointer;
  font-size: var(--fs-small); font-weight: 600;
}
.op-expand[aria-expanded=false] svg { transform: rotate(-90deg); }
.op-expand:hover { text-decoration: underline; }
.op-kinds {
  display: grid; gap: var(--sp-2); min-width: 0; background: var(--surface-2);
  padding: var(--sp-3); margin-bottom: var(--sp-3); border-radius: var(--r-ctl);
}
.op-kinds fieldset { border: none; padding: 0; margin: 0; min-width: 0; }
.op-kinds legend { font-weight: 600; padding: var(--sp-2) 0; font-size: var(--fs-small); }
.op-kinds legend span { color: var(--fg-muted); font-weight: 400; }
.op-kinds .op-filter { width: 100%; }
.op-kind {
  display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: var(--sp-2); align-items: center;
  font-size: var(--fs-small); border-top: 1px solid var(--border); padding: var(--sp-2) 0; overflow-wrap: anywhere;
}
.op-panel .op-caution { color: color-mix(in srgb, var(--danger) 75%, var(--fg)); }
.op-switch {
  width: 38px; height: 22px; flex: none; background: var(--fg-muted); border-radius: 12px;
  cursor: pointer; border: none; padding: 3px; display: flex; align-items: center;
}
.op-switch::after { content: ''; width: 16px; height: 16px; border-radius: 50%; background: white; }
.op-switch[aria-checked=true] { background: var(--brand); justify-content: flex-end; }
.op-panel :disabled { cursor: default; opacity: .55; }
.op-panel :focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
@media (max-width: 430px) {
  .op-row, .op-master { gap: var(--sp-2); }
  .op-master { padding: var(--sp-3); }
}
@media (max-width: 380px) {
  .op-kind { grid-template-columns: minmax(0, 1fr); }
  .op-row { display: grid; grid-template-columns: 1fr auto auto; }
  .op-row .op-identity {
    grid-column: 1 / -1; display: flex; align-items: baseline;
    flex-wrap: wrap; gap: 0 var(--sp-2);
  }
  .op-example { justify-self: start; }
}
</style>
