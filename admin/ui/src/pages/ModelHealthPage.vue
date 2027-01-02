<script setup lang="ts">
/**
 * 模型健康 /model-health：独立答案页。
 *
 * 解决的事故（2027-01-01）：`deepseek-v4.1-flash` 在 workbuddy 上触发 6004
 * 日额度冷却，但客户端只看到「号池里没有可用账号」——不知道是哪个模型、
 * 哪个账号、什么时候恢复、还有哪些模型能用。
 *
 * 数据源：GET /api/stats/model-health/overview（一次铺开 模型 × 平台）。
 * 额度口径（2027-01-02 修订）：免费模型约 50M；积分/付费模型 150M~200M、
 * 不固定（区间预估）。剩余 = 单账号预估上限 − 当前滚动 24h 窗口已用（只算可用号），
 * 随当前消耗动态变化。这些都是本地预估，真实额度以上游 resetAt 为准。
 */
import { computed, h, onBeforeUnmount, onMounted, ref, type VNodeChild } from 'vue'
import { NInput, NSelect } from 'naive-ui'
import { RefreshCw, ShieldAlert } from 'lucide-vue-next'
import PageHeader from '@/layout/PageHeader.vue'
import {
  Badge,
  Btn,
  Card,
  DataTable,
  ErrorBlock,
  type TableColumn,
  type TableRow,
} from '@/components'
import { usePlatformStore } from '@/stores/platform'
import { useRevisit } from '@/composables'
import { errorMessage } from '@/utils/error'
import { useI18n } from '@/i18n'
import {
  listModelHealthOverview,
  type ModelHealthOverviewItem,
  type ModelHealthOverviewPayload,
  type ModelHealthOverviewPlatform,
} from '@/api/models'

const { t } = useI18n()
const platformStore = usePlatformStore()

const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const payload = ref<ModelHealthOverviewPayload | null>(null)
const q = ref('')
const statusFilter = ref('all')

const STATUS_LABEL = computed<Record<string, string>>(() => ({
  ready: t('page.modelHealth.status.ready'),
  cooling: t('page.modelHealth.status.cooling'),
  no_accounts: t('page.modelHealth.status.noAccounts'),
  busy: t('page.modelHealth.status.busy'),
  disabled: t('page.modelHealth.status.disabled'),
  waf_paused: t('page.modelHealth.status.wafPaused'),
}))

const STATUS_TONE: Record<string, 'ok' | 'warn' | 'danger' | 'neutral'> = {
  ready: 'ok',
  cooling: 'warn',
  busy: 'warn',
  no_accounts: 'danger',
  disabled: 'neutral',
  waf_paused: 'danger',
}

const statusOptions = computed(() => [
  { label: t('page.modelHealth.filter.all'), value: 'all' },
  { label: t('page.modelHealth.status.ready'), value: 'ready' },
  { label: t('page.modelHealth.status.cooling'), value: 'cooling' },
  { label: t('page.modelHealth.status.noAccounts'), value: 'no_accounts' },
  { label: t('page.modelHealth.status.busy'), value: 'busy' },
  { label: t('page.modelHealth.status.disabled'), value: 'disabled' },
])

const items = computed<ModelHealthOverviewItem[]>(() => payload.value?.items || [])
const totals = computed(() => payload.value?.totals || {
  models: 0, ready: 0, cooling: 0, unavailable: 0, disabled: 0,
})

const filtered = computed(() => {
  const keyword = q.value.trim().toLowerCase()
  return items.value.filter((item) => {
    if (statusFilter.value !== 'all' && item.status !== statusFilter.value) return false
    if (!keyword) return true
    const platforms = Object.values(item.platforms || {})
      .map((p) => p.platform)
      .join(' ')
    return (
      item.model.toLowerCase().includes(keyword) ||
      platforms.toLowerCase().includes(keyword) ||
      (STATUS_LABEL.value[item.status] || '').toLowerCase().includes(keyword)
    )
  })
})

const summaryText = computed(() =>
  t('page.modelHealth.summary', {
    models: totals.value.models,
    ready: totals.value.ready,
    cooling: totals.value.cooling,
    unavailable: totals.value.unavailable,
  }),
)

const quotaNote = computed(() => {
  const snap = payload.value
  if (!snap) return ''
  return t('page.modelHealth.quotaNote', {
    tokens: fmtTokens(Number(snap.quota_estimate_tokens || 0)),
    source: snap.quota_estimate_source === 'env'
      ? t('page.modelHealth.quotaSourceEnv')
      : t('page.modelHealth.quotaSourceDefault'),
  })
})

function fmtTokens(value: number | null | undefined): string {
  const n = Number(value || 0)
  if (n >= 1_000_000_000) return (n / 1_000_000_000).toFixed(2).replace(/\.?0+$/, '') + 'B'
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1).replace(/\.0$/, '') + 'M'
  if (n >= 1_000) return Math.round(n / 1_000) + 'K'
  return String(Math.round(n))
}

function platformList(item: ModelHealthOverviewItem): ModelHealthOverviewPlatform[] {
  return Object.values(item.platforms || {})
}

let controller: AbortController | null = null

async function load(silent = false): Promise<void> {
  controller?.abort()
  const current = new AbortController()
  controller = current
  if (silent) refreshing.value = true
  else loading.value = true
  error.value = ''
  try {
    const data = await listModelHealthOverview(platformStore.selector, current.signal)
    if (controller !== current) return
    payload.value = data
  } catch (err) {
    if (controller !== current) return
    error.value = errorMessage(err)
  } finally {
    if (controller === current) {
      controller = null
      loading.value = false
      refreshing.value = false
    }
  }
}

function renderModel(row: TableRow): VNodeChild {
  const item = row as unknown as ModelHealthOverviewItem
  return h('div', { class: 'pmh-model' }, [
    h('div', { class: 'pmh-model__name' }, [
      h('span', { class: 'pmh-model__id mono' }, item.model),
      item.free
        ? h(Badge, { tone: 'ok' }, { default: () => t('page.modelHealth.free') })
        : null,
    ]),
    h('div', { class: 'pmh-model__meta' }, [
      t('page.modelHealth.platformCount', {
        enabled: item.enabled_platforms,
        total: item.platform_count,
      }),
    ]),
  ])
}

function renderStatus(row: TableRow): VNodeChild {
  const item = row as unknown as ModelHealthOverviewItem
  return h('div', { class: 'pmh-status' }, [
    h(Badge, { tone: STATUS_TONE[item.status] || 'neutral', dot: true }, {
      default: () => STATUS_LABEL.value[item.status] || item.status,
    }),
    item.earliest_model_recovery_cn
      ? h('span', { class: 'pmh-status__recovery' },
          t('page.modelHealth.recoverAt', { time: item.earliest_model_recovery_cn }))
      : null,
  ])
}

function renderAccounts(row: TableRow): VNodeChild {
  const item = row as unknown as ModelHealthOverviewItem
  const tone = item.available_accounts === 0 && item.eligible_accounts > 0
    ? 'pmh-accounts--dead'
    : 'pmh-accounts--ok'
  const parts: VNodeChild[] = [
    h('span', { class: `pmh-accounts ${tone} tnum` }, [
      `${item.available_accounts}/${item.eligible_accounts}`,
    ]),
    h('span', { class: 'pmh-sub' }, t('page.modelHealth.accountsHint')),
  ]
  if (item.limited_accounts > 0) {
    parts.push(
      h('span', { class: 'pmh-sub pmh-warn' },
        t('page.modelHealth.limitedCount', { count: item.limited_accounts })),
    )
  }
  return h('div', { class: 'pmh-cell' }, parts)
}

function renderUsage(row: TableRow): VNodeChild {
  const item = row as unknown as ModelHealthOverviewItem
  return h('div', { class: 'pmh-cell' }, [
    h('span', { class: 'tnum' }, fmtTokens(item.used_24h_tokens)),
    h('span', { class: 'pmh-sub' }, t('page.modelHealth.last24h')),
  ])
}

function quotaRange(item: ModelHealthOverviewItem): { min: number; max: number } {
  const max = Number(item.quota_estimate_max_tokens || item.quota_estimate_tokens || 0)
  const min = Number(item.quota_estimate_min_tokens || max)
  return { min, max }
}

function renderQuota(row: TableRow): VNodeChild {
  const item = row as unknown as ModelHealthOverviewItem
  const { min, max } = quotaRange(item)
  const remaining = Number(item.est_remaining_tokens || 0)
  const used = Number(item.used_24h_tokens || 0)
  const ratio = max > 0 ? Math.min(1, Math.max(0, used / max)) : 0
  const barTone = ratio >= 0.95 ? 'is-danger' : ratio >= 0.75 ? 'is-warn' : 'is-ok'
  const rangeText = min !== max ? `${fmtTokens(min)}~${fmtTokens(max)}` : fmtTokens(max)
  return h('div', { class: 'pmh-cell pmh-quota' }, [
    h('div', { class: 'pmh-quota__numbers' }, [
      h('span', { class: 'tnum' }, fmtTokens(remaining)),
      h('span', { class: 'pmh-sub' }, ` / ${rangeText}`),
    ]),
    h('div', { class: 'pmh-quota__bar' }, [
      h('i', { class: `pmh-quota__fill ${barTone}`, style: { width: `${Math.round(ratio * 100)}%` } }),
    ]),
    h('span', { class: 'pmh-sub' },
      t('page.modelHealth.usedOfQuota', { used: fmtTokens(used), pct: Math.round(ratio * 100) })),
  ])
}

function renderCooldown(row: TableRow): VNodeChild {
  const item = row as unknown as ModelHealthOverviewItem
  const lines: VNodeChild[] = []
  for (const p of platformList(item)) {
    if (!p.enabled) continue
    if (!p.cooldowns?.length) continue
    for (const c of p.cooldowns) {
      const bits = [
        p.platform,
        c.account_name,
        c.upstream_code ? `code ${c.upstream_code}` : '',
        c.until_cn ? t('page.modelHealth.untilCn', { time: c.until_cn }) : '',
      ].filter(Boolean)
      lines.push(
        h('div', { class: 'pmh-cooldown__line' }, [
          h('span', { class: 'pmh-cooldown__dot' }),
          h('span', {}, bits.join(' · ')),
        ]),
      )
    }
  }
  if (!lines.length) {
    const platforms = platformList(item).filter((p) => p.enabled)
    if (!platforms.length) {
      return h('span', { class: 'pmh-sub' }, t('page.modelHealth.noEnabledPlatform'))
    }
    return h('span', { class: 'pmh-sub pmh-ok' }, t('page.modelHealth.noCooldown'))
  }
  return h('div', { class: 'pmh-cell pmh-cooldown' }, lines)
}

const columns = computed<TableColumn[]>(() => [
  {
    key: 'model',
    title: t('page.modelHealth.col.model'),
    mobile: 'title',
    minWidth: 240,
    render: renderModel,
  },
  {
    key: 'status',
    title: t('page.modelHealth.col.status'),
    mobile: 'meta',
    width: 168,
    render: renderStatus,
  },
  {
    key: 'accounts',
    title: t('page.modelHealth.col.accounts'),
    mobile: 'meta',
    width: 140,
    render: renderAccounts,
  },
  {
    key: 'usage',
    title: t('page.modelHealth.col.usage'),
    mobile: 'meta',
    width: 120,
    render: renderUsage,
  },
  {
    key: 'quota',
    title: t('page.modelHealth.col.quota'),
    mobile: 'title',
    width: 220,
    render: renderQuota,
  },
  {
    key: 'cooldown',
    title: t('page.modelHealth.col.cooldown'),
    mobile: 'meta',
    minWidth: 260,
    render: renderCooldown,
  },
])

let offPlatform: (() => void) | null = null

useRevisit(() => {
  if (payload.value !== null) void load(true)
}, { minIntervalMs: 10_000 })

onMounted(() => {
  void load()
  offPlatform = platformStore.onChange(() => void load(true))
})

onBeforeUnmount(() => {
  controller?.abort()
  controller = null
  offPlatform?.()
  offPlatform = null
})
</script>

<template>
  <div class="pmh-page">
    <PageHeader :title="t('page.modelHealth.title')" :help="t('page.modelHealth.help')">
      <template #meta>
        <Badge tone="neutral">{{ summaryText }}</Badge>
        <Badge v-if="payload?.checked_at_cn" tone="neutral">
          {{ t('page.modelHealth.checkedAt', { time: payload.checked_at_cn }) }}
        </Badge>
      </template>
      <template #actions>
        <Btn variant="quiet" :icon="RefreshCw" :loading="refreshing" @click="load(true)">
          {{ t('common.refresh') }}
        </Btn>
      </template>
    </PageHeader>

    <Card class="pmh-toolbar">
      <div class="pmh-toolbar__row">
        <n-input
          v-model:value="q"
          class="pmh-search"
          :placeholder="t('page.modelHealth.searchPlaceholder')"
          clearable
        />
        <n-select
          v-model:value="statusFilter"
          class="pmh-select"
          :options="statusOptions"
        />
        <span class="pmh-toolbar__note">{{ quotaNote }}</span>
      </div>
    </Card>

    <Card flush class="pmh-card">
      <div class="pmh-body">
        <ErrorBlock v-if="error" :title="t('page.modelHealth.loadFailed', { error })" @retry="load()" />
        <div v-else-if="loading && !payload" class="pmh-skeleton" aria-busy="true">
          <div v-for="i in 6" :key="i" class="pmh-skeleton__row" />
        </div>
        <DataTable
          v-else
          table-id="model-health"
          :columns="columns"
          :data="filtered as unknown as TableRow[]"
          row-key="model"
          :pagination="false"
          :loading="loading"
          :refreshing="refreshing"
          :empty-description="t('page.modelHealth.empty')"
        />
      </div>
    </Card>

    <p v-if="payload" class="pmh-footnote">
      <ShieldAlert :size="13" aria-hidden="true" />
      {{ t('page.modelHealth.footnote') }}
    </p>
  </div>
</template>

<style scoped>
.pmh-page {
  display: grid;
  gap: var(--sp-4);
  min-width: 0;
}

.pmh-toolbar__row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--sp-3);
}

.pmh-search {
  width: 260px;
  max-width: 100%;
}

.pmh-select {
  width: 170px;
}

.pmh-toolbar__note {
  margin-left: auto;
  font-size: var(--fs-small);
  color: var(--fg-faint);
}

.pmh-body {
  padding: var(--sp-3) var(--sp-5) var(--sp-5);
  min-width: 0;
}

.pmh-skeleton {
  display: grid;
  gap: var(--sp-2);
  padding: var(--sp-3) 0;
}

.pmh-skeleton__row {
  height: 44px;
  border-radius: var(--r-chip);
  background: var(--surface-2);
}

.pmh-footnote {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  margin: 0;
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-faint);
}

:deep(.pmh-model) {
  display: grid;
  gap: 2px;
  min-width: 0;
}

:deep(.pmh-model__name) {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}

:deep(.pmh-model__id) {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--fg);
}

:deep(.pmh-model__meta),
:deep(.pmh-sub) {
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-faint);
}

:deep(.pmh-status) {
  display: grid;
  gap: 2px;
}

:deep(.pmh-status__recovery) {
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--warn);
}

:deep(.pmh-cell) {
  display: grid;
  gap: 2px;
  min-width: 0;
}

:deep(.pmh-accounts) {
  font-size: var(--fs-h3, 15px);
  font-weight: 600;
  color: var(--fg);
}

:deep(.pmh-accounts--dead) {
  color: var(--danger, var(--warn));
}

:deep(.pmh-accounts--ok) {
  color: var(--ok);
}

:deep(.pmh-warn) {
  color: var(--warn);
}

:deep(.pmh-ok) {
  color: var(--ok);
}

:deep(.pmh-quota__numbers) {
  display: flex;
  align-items: baseline;
  gap: 2px;
}

:deep(.pmh-quota__bar) {
  height: 4px;
  border-radius: 999px;
  background: var(--surface-2);
  overflow: hidden;
}

:deep(.pmh-quota__fill) {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: var(--fg-muted);
}

:deep(.pmh-quota__fill.is-ok) {
  background: var(--ok);
}

:deep(.pmh-quota__fill.is-warn) {
  background: var(--warn);
}

:deep(.pmh-quota__fill.is-danger) {
  background: var(--danger, var(--warn));
}

:deep(.pmh-cooldown) {
  gap: 3px;
}

:deep(.pmh-cooldown__line) {
  display: flex;
  align-items: baseline;
  gap: var(--sp-1);
  font-size: var(--fs-small);
  line-height: var(--lh-small);
  color: var(--fg-2);
  overflow-wrap: anywhere;
}

:deep(.pmh-cooldown__dot) {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--warn);
  transform: translateY(-1px);
}
</style>
