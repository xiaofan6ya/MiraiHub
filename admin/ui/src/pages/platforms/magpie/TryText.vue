<!-- Adapted from yetone/magpie, internal/gui/assets/masktry.js and app.css (MIT). -->
<script setup lang="ts">
import { computed, onDeactivated, onScopeDispose, ref, shallowRef, useId, watch } from 'vue'
import { FlaskConical, ShieldCheck } from 'lucide-vue-next'
import { tryMagpie, type MagpiePolicy, type MagpieTrial } from '@/api/magpie'
import { useI18n } from '@/i18n'
import { useInsightsLabels } from './InsightsLabels'

const props = defineProps<{ policy: MagpiePolicy; disabled: boolean }>()
const { locale, t } = useI18n()
const { labels, category, fmt } = useInsightsLabels()
const zh = computed(() => locale.value === 'zh-CN')
const copy = computed(() => zh.value ? {
  title: '试用当前草稿', sample: '填入示例', clear: '清空', cancel: '取消', run: '试用脱敏',
  scope: '请用虚构内容试用，无需保存或开启总开关。内置邮箱规则会跳过 example.com、.test 等示例域名。',
  privacy: '试用时，文本和草稿仅提交给 MiraiHub 管理服务器脱敏，不会发给星驰。原文不写入脱敏记录、日志、本地存储或网址。',
  before: '原文', after: '脱敏结果', prompt: '输入虚构的测试文本，或填入示例。',
  long: '文本超过 8192 个字符，请缩短后再试。', pending: '正在试用当前草稿…',
  error: '试用失败。请检查草稿中的规则和脱敏服务，然后重试。',
  blocked: '已拦截。按当前草稿，整条请求会被拦截，无需还原。',
  warn: '仅警告的内容会保留原文。', none: '未命中任何规则。', skipped: '没有需要还原的内容。',
  pass: '还原验证通过，与原文一致。', fail: '还原验证未通过，请检查结果。',
} : {
  title: 'Test the current draft', sample: 'Use example', clear: 'Clear', cancel: 'Cancel', run: 'Try masking',
  scope: 'Use fictional data. You can test an unsaved draft even when masking is off. The email detector skips example.com, .test and other reserved domains.',
  privacy: 'Only the MiraiHub admin server receives your draft and text for masking. The test never contacts Xingchi or writes your text to masking history, logs, local storage or URLs.',
  before: 'Original text', after: 'Masked text', prompt: 'Enter fictional text or use the example.',
  long: 'Shorten the text to 8192 characters or fewer.', pending: 'Testing the current draft…',
  error: 'Test failed. Check the draft rules and the masking service, then try again.',
  blocked: 'Blocked. This draft would stop the entire request. No restoration is needed.',
  warn: 'Warn-only matches remain in plain text.', none: 'No matches.', skipped: 'Nothing to restore.',
  pass: 'Restoration verified. The text matches the original.', fail: 'Restoration check failed. Review the result.',
})

const id = useId()
const text = ref('')
const length = computed(() => Array.from(text.value).length)
const tooLong = computed(() => length.value > 8192)
const current = shallowRef<AbortController>()
const failed = ref(false)
const result = shallowRef<MagpieTrial>()
const ready = computed(() => !props.disabled && !current.value && !tooLong.value && !!text.value.trim())
const masked = computed(() => result.value?.hits.some(hit => hit.action === 'mask'))
const parts = computed(() => masked.value && !result.value?.blocked
  ? result.value?.after.split(/(\{\{[A-Z][A-Z0-9_]{0,23}_[a-z2-7]{8}\}\})/g)
  : [result.value?.after])

function reset() {
  current.value?.abort()
  current.value = undefined
  result.value = undefined
  failed.value = false
}
function clear() {
  reset()
  text.value = ''
}
function example() {
  reset()
  const address = 'demo-finch' + '@mirai-fixture.org'
  text.value = (zh.value ? '虚构测试邮箱 ' : 'Fictional test email ') + address + '\npassword=' + 'demo-only-finch-732'
}
watch([text, () => props.policy], reset, { deep: true, flush: 'sync' })
watch(() => props.disabled, locked => { if (locked && current.value) reset() })
onDeactivated(clear)
onScopeDispose(reset)

const count = (n: number) => Number.isSafeInteger(n) && n >= 0
function trialCategory(kind: string) {
  const name = category(kind)
  return name === `privacy.kind.${kind}` ? labels.value.CUSTOM : name
}
function valid(r: MagpieTrial) {
  return r && typeof r.after === 'string' && typeof r.roundtrip === 'boolean' && typeof r.blocked === 'boolean' &&
    count(r.restored) && count(r.unresolved) && Array.isArray(r.hits) && r.hits.every(h =>
      h && typeof h.kind === 'string' && /^[A-Z][A-Z0-9_]{0,23}$/.test(h.kind) &&
      ['rule', 'known', 'word', 'yours'].includes(h.by) &&
      ['mask', 'warn', 'block'].includes(h.action) && count(h.count) && h.count > 0) &&
    r.blocked === r.hits.some(h => h.action === 'block')
}
async function run() {
  if (!ready.value) return
  reset()
  const request = new AbortController()
  current.value = request
  try {
    const reply = await tryMagpie(props.policy, text.value, request.signal)
    if (current.value !== request) return
    if (!valid(reply)) throw new Error()
    result.value = reply
  } catch {
    // A server error could echo submitted text. Show only a local message.
    if (current.value === request) failed.value = true
  } finally {
    if (current.value === request) current.value = undefined
  }
}
</script>

<template>
  <section class="trial" :aria-label="copy.title">
    <div class="card">
      <div class="row">
        <h3>{{ copy.title }}</h3>
        <span class="mode">{{ labels.mode }} · {{ t(`privacy.${policy.mode}`) }}</span>
      </div>
      <p :id="id + '-help'">{{ copy.scope }} {{ copy.privacy }}</p>
      <div class="row">
        <label :for="id">{{ copy.before }}</label>
        <button type="button" @click="example">{{ copy.sample }}</button>
        <button type="button" :disabled="!text" @click="clear">{{ copy.clear }}</button>
      </div>
      <textarea
        :id="id" v-model="text" rows="4" spellcheck="false" autocomplete="off" autocorrect="off"
        autocapitalize="off" :placeholder="copy.prompt" :aria-invalid="tooLong"
        :aria-describedby="id + '-help ' + id + '-count'" @keydown.stop
      />
      <div class="row">
        <span :id="id + '-count'" :class="{ block: tooLong }">{{ length }} / 8192</span>
        <button v-if="current" type="button" @click="reset">{{ copy.cancel }}</button>
        <button type="button" class="run" :disabled="!ready" @click="run">
          <FlaskConical :size="15" aria-hidden="true" />{{ copy.run }}
        </button>
      </div>
      <p v-if="tooLong || failed" role="alert" class="block">{{ tooLong ? copy.long : copy.error }}</p>
      <p v-if="current" role="status">{{ copy.pending }}</p>
    </div>
    <div v-if="result" class="card">
      <h3>{{ copy.after }}</h3>
      <div role="status">
        <p v-if="result.blocked" class="block">{{ copy.blocked }}</p>
        <p v-else-if="!result.hits.length">{{ copy.none }}</p>
        <p v-if="result.hits.some(hit => hit.action === 'warn')" class="warn">{{ copy.warn }}</p>
      </div>
      <pre v-if="!result.blocked" tabindex="0"><template v-for="(part, i) in parts" :key="i"><mark v-if="i % 2">{{ part }}</mark><template v-else>{{ part }}</template></template></pre>
      <table v-if="result.hits.length">
        <thead><tr>
          <th scope="col">{{ labels.kind }}</th><th scope="col">{{ labels.foundBy }}</th>
          <th scope="col">{{ labels.action }}</th><th scope="col">{{ labels.count }}</th>
        </tr></thead>
        <tbody>
          <tr v-for="(hit, i) in result.hits" :key="i">
            <td>{{ trialCategory(hit.kind) }}</td><td>{{ labels[hit.by] }}</td>
            <td :class="hit.action">{{ labels[hit.action] }}</td><td>{{ fmt(hit.count) }}</td>
          </tr>
        </tbody>
      </table>
      <div v-if="!result.blocked" class="row" role="status">
        <span v-if="!masked && !result.unresolved">{{ copy.skipped }}</span>
        <span v-else-if="result.roundtrip && !result.unresolved" class="verified">
          <ShieldCheck :size="16" aria-hidden="true" />{{ copy.pass }}
        </span>
        <span v-else class="block">{{ copy.fail }}</span>
        <span>{{ fmt(result.restored) }}{{ labels.restored }}</span>
        <span :class="{ block: result.unresolved }">{{ fmt(result.unresolved) }}{{ labels.unresolved }}</span>
      </div>
    </div>
  </section>
</template>

<style scoped>
.trial, .card { display: grid; grid-template-columns: minmax(0, 1fr); min-width: 0; gap: var(--sp-3); }
.trial {
  container-type: inline-size; font-size: var(--fs-small); line-height: 1.5; font-variant-numeric: tabular-nums;
  color: var(--fg); overflow-wrap: anywhere;
}
.card { padding: var(--sp-4) var(--sp-5); border: 1px solid var(--border); border-radius: var(--r-lg); background: var(--surface); gap: var(--sp-2); }
.row, .verified, .run { display: flex; align-items: center; gap: var(--sp-1) var(--sp-3); }
.row { flex-wrap: wrap; color: var(--fg-2); }
.row > :first-child { margin-inline-end: auto; }
h3, label { color: var(--fg); font-weight: 600; margin: 0; }
h3 { font-size: var(--fs-body); }
p { margin: 0; color: var(--fg-2); }
.mode { color: var(--fg-2); background: var(--surface-2); padding: var(--sp-1) var(--sp-2); border-radius: var(--r-chip); }
button { font: inherit; color: var(--brand); cursor: pointer; padding: 0; min-height: 32px; max-width: 100%; border: none; background: none; }
button:disabled { opacity: .6; cursor: default; }
button:hover:not(:disabled, .run) { text-decoration: underline; }
.run { padding-inline: var(--sp-3); border-radius: var(--r-ctl); background: var(--brand); color: var(--brand-fg); gap: var(--sp-1); }
.run:hover:not(:disabled) { background: var(--brand-hover); }
:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
textarea, pre {
  width: 100%; box-sizing: border-box; color: var(--fg); background: var(--surface);
  font: var(--fs-small)/1.6 var(--font-mono); padding: var(--sp-3); margin: 0;
  border: 1px solid var(--border-strong); border-radius: var(--r-ctl); white-space: pre-wrap; overflow-wrap: anywhere;
}
textarea { resize: vertical; min-height: 6em; }
pre { background: var(--surface-2); border-color: var(--border); max-height: 18em; overflow: auto; }
mark { background: var(--brand-soft); color: var(--brand-hover); }
.block { color: var(--danger); }
.warn { color: color-mix(in srgb, var(--warn) 55%, var(--fg)); }
.verified { color: color-mix(in srgb, var(--ok) 65%, var(--fg)); gap: var(--sp-1); }
table { width: 100%; table-layout: fixed; border-collapse: collapse; }
td, th { border-bottom: 1px solid var(--border); padding: var(--sp-2) var(--sp-1); text-align: start; }
th { font-weight: 500; color: var(--fg-2); }
td:last-child, th:last-child { text-align: end; }
@container (max-width: 450px) {
  .card { padding: var(--sp-3); }
  .row { column-gap: var(--sp-2); }
  button { min-height: 40px; }
  .row[role=status] > :first-child { width: 100%; }
}
</style>
