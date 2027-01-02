<!-- Adapted from yetone/magpie e004e9c, plugins/redact/page.js and redact.css (MIT). -->
<script setup lang="ts">
import { computed, useId } from 'vue'
import { ChevronRight } from 'lucide-vue-next'
import type { MagpieRecord, MagpieHit } from '@/api/magpie'
import { rankKinds } from './InsightsHistory'
import { useInsightsLabels } from './InsightsLabels'

const props = defineProps<{
  records: MagpieRecord[]
  groups: ReturnType<typeof rankKinds>
  expanded: number | string | null
  byKind: boolean
  selectedKind: string
}>()
const emit = defineEmits<{ toggle: [id: number | string]; drill: [kind: string] }>()
const { labels, t, fmt, category, dayLabel, clock } = useInsightsLabels()
const prefix = useId()
const rows = computed(() => {
  if (props.byKind) {
    return props.groups.map(group => ({
      id: group.kind, hits: group.hits, total: group.total, item: null, day: '', ranked: [],
    }))
  }
  let previousDay = ''
  return props.records.map(item => {
    // Keep day boundaries aligned with the backend's UTC+8 period.
    const date = new Date((item.at + 8 * 3600) * 1000).toISOString().slice(0, 10)
    const day = date !== previousDay ? dayLabel(date) : ''
    previousDay = date
    const ranked = rankKinds(item.hits)
    const selected = ranked.findIndex(row => row.kind === props.selectedKind)
    if (selected > 0) ranked.unshift(...ranked.splice(selected, 1))
    return {
      id: item.id, hits: item.hits, total: ranked.reduce((n, g) => n + g.total, 0), item, day, ranked,
    }
  })
})
function visibleActions(hits: MagpieHit[]) {
  return [...new Set(hits.map(hit => hit.action))]
}
</script>

<template>
  <div class="msk-group">
    <template v-for="row in rows" :key="row.id">
      <h4 v-if="row.day" class="msk-gday">{{ row.day }}</h4>
      <div class="msk-line">
        <button
          type="button" class="msk-row" :aria-expanded="expanded === row.id"
          :aria-controls="expanded === row.id ? prefix + row.id : undefined" @click="emit('toggle', row.id)"
        >
          <template v-if="row.item">
            <span class="msk-time">{{ clock(row.item.at) }}</span>
            <span class="msk-state" :class="row.item.result">
              {{ row.item.result === 'blocked' ? labels.held : labels[row.item.result] }}
            </span>
            <span class="msk-kinds">
              <span v-for="group in row.ranked.slice(0, 3)" :key="group.kind" class="msk-kind">
                {{ category(group.kind) }} <b>×{{ fmt(group.total) }}</b>
              </span>
              <span v-if="row.ranked.length > 3">+{{ row.ranked.length - 3 }}</span>
            </span>
          </template>
          <template v-else>
            <span class="msk-name">{{ category(String(row.id)) }}</span>
            <span class="msk-actions">
              <span v-for="action in visibleActions(row.hits)" :key="action" :class="action">{{ labels[action] }}</span>
            </span>
            <span class="msk-share"><i :style="{ width: row.total / groups[0].total * 100 + '%' }" /></span>
          </template>
          <b class="msk-n"><span class="mh-sr-only">{{ labels.count }}</span>{{ fmt(row.total) }}</b>
          <ChevronRight :size="14" aria-hidden="true" />
        </button>
        <div v-if="expanded === row.id" :id="prefix + row.id" class="msk-detail">
          <div v-if="row.item" class="msk-meta">
            <span>{{ labels.mode }} · {{ t(`privacy.${row.item.mode}`) }}</span>
            <template v-if="row.item.result !== 'blocked'">
              <span>{{ fmt(row.item.restored) }}{{ labels.restored }}</span>
              <span :class="{ block: row.item.unresolved }">{{ fmt(row.item.unresolved) }}{{ labels.unresolved }}</span>
            </template>
          </div>
          <p v-if="row.item?.result === 'closed'" class="msk-explain">{{ labels.closedHint }}</p>
          <p v-if="row.hits.some(hit => hit.action === 'warn')" class="msk-explain">{{ labels.warnHint }}</p>
          <table>
            <thead>
              <tr>
                <th v-if="row.item" scope="col">{{ labels.kind }}</th>
                <th scope="col">{{ labels.foundBy }}</th><th scope="col">{{ labels.action }}</th>
                <th scope="col">{{ labels.count }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(hit, i) in row.hits" :key="i">
                <td v-if="row.item">{{ category(hit.kind) }}</td>
                <td>{{ labels[hit.by] }}</td><td :class="hit.action">{{ labels[hit.action] }}</td>
                <td>{{ fmt(hit.count) }}</td>
              </tr>
            </tbody>
          </table>
          <button v-if="!row.item" type="button" class="msk-drill" @click="emit('drill', String(row.id))">
            {{ labels.drill }}<ChevronRight :size="14" aria-hidden="true" />
          </button>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
:where(button) {
  font: inherit; color: inherit; cursor: pointer; padding: 0; min-height: 32px;
  max-width: 100%; border: 0; background: none;
}
.msk-gday { font-size: var(--fs-small); color: var(--fg-2); margin: var(--sp-3) 0 var(--sp-1); font-weight: 600; }
.msk-line { border-bottom: 1px solid var(--border); }
.msk-row {
  display: flex; align-items: center; gap: var(--sp-3); width: 100%; min-height: 42px;
  padding: var(--sp-2); text-align: start; font-size: var(--fs-h3);
}
.msk-row:hover, .msk-row[aria-expanded=true] { background: var(--surface-2); }
.msk-row[aria-expanded=true] svg { transform: rotate(90deg); }
.msk-row svg { color: var(--fg-muted); flex: none; }
.msk-time, .msk-state { color: var(--fg-2); flex: none; }
.msk-kinds, .msk-actions, .msk-meta { display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-1) var(--sp-2); }
.msk-kinds { margin-inline-start: auto; justify-content: end; }
.msk-kind, .msk-actions span, .blocked {
  display: inline-flex; gap: var(--sp-1); font-size: var(--fs-small); color: var(--fg-2);
  padding: 1px var(--sp-2); border: 1px solid var(--border); border-radius: 50px; align-items: baseline;
}
.msk-kind b { font-weight: 500; }
.msk-actions .block, .blocked, .block { color: var(--danger); }
.msk-actions .warn, .closed, .warn { color: color-mix(in srgb, var(--warn) 55%, var(--fg)); }
.blocked { border-color: transparent; background: var(--danger-soft); }
.msk-n { min-width: 2em; text-align: end; font-weight: 600; }
.msk-name { flex: 0 1 25%; font-weight: 500; }
.msk-actions { flex: 0 1 24%; }
.msk-share { flex: 1; }
.msk-share i { display: block; height: 2px; background: var(--brand); opacity: .65; }
.msk-detail { padding: var(--sp-2) var(--sp-3); background: var(--surface-2); }
.msk-meta { gap: var(--sp-1) var(--sp-4); margin-bottom: var(--sp-2); }
.msk-explain { color: var(--fg-2); margin: 0 0 var(--sp-2); }
.msk-drill { display: inline-flex; gap: var(--sp-1); align-items: center; color: var(--brand); }
table { border-collapse: collapse; width: 100%; table-layout: fixed; }
td, th { padding: var(--sp-1); text-align: start; border-top: 1px solid var(--border); }
th { font-weight: 500; color: var(--fg-2); }
td:last-child, th:last-child { text-align: end; }
@container (max-width: 580px) {
  .msk-row { display: grid; grid-template-columns: auto 1fr auto auto; gap: var(--sp-2); }
  .msk-kinds { grid-row: 2; grid-column: 1 / -1; justify-content: start; margin: 0; }
  .msk-state { justify-self: start; }
  .msk-share { display: none; }
  .msk-name { max-width: 28cqi; }
  .msk-detail { padding: var(--sp-2) var(--sp-1); }
}
</style>
