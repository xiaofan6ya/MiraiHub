<!-- Adapted from yetone/magpie e004e9c, plugins/redact/client.js, page.js and redact.css (MIT). -->
<script setup lang="ts">
import { RefreshCw, Settings2 } from 'lucide-vue-next'
import { useInsightsHistory } from './InsightsHistory'
import { useInsightsLabels } from './InsightsLabels'
import InsightsOverview from './InsightsOverview.vue'
import InsightsRecords from './InsightsRecords.vue'

defineProps<{ enabled: boolean }>()
const emit = defineEmits<{ configure: []; 'try-sample': [] }>()
const { labels, category } = useInsightsLabels()
const {
  days, kind, action, byKind, expanded, history, pending, failure, paused, kinds, groups,
  read, filter, range, toggle, view,
} = useInsightsHistory()
const actions = ['', 'mask', 'warn', 'block'] as const
</script>

<template>
  <section class="insights" :aria-label="labels.overview">
    <section class="msk-card">
      <div class="msk-head">
        <div class="msk-title">
          <h3>{{ labels.overview }}</h3>
          <p>{{ enabled ? labels.scope : labels.disabled }}</p>
        </div>
        <button type="button" class="msk-link" @click="emit('configure')">
          <Settings2 :size="14" aria-hidden="true" />{{ labels.configure }}
        </button>
        <div class="msk-seg" role="group" :aria-label="labels.range">
          <button type="button" :aria-pressed="days === 7" @click="range(7)">{{ labels.week }}</button>
          <button type="button" :aria-pressed="days === 30" @click="range(30)">{{ labels.month }}</button>
        </div>
      </div>
      <InsightsOverview v-if="history" :summary="history" />
      <div v-else-if="!failure" role="status" class="msk-loading">
        {{ labels.loading }}<span class="mh-skeleton" /><span class="mh-skeleton" />
      </div>
    </section>

    <template v-if="history">
      <div class="msk-bar">
        <div class="msk-seg" role="group" :aria-label="labels.view">
          <button type="button" :aria-pressed="!byKind" @click="view(false)">{{ labels.requestsView }}</button>
          <button type="button" :aria-pressed="byKind" @click="view(true)">{{ labels.groupsView }}</button>
        </div>
        <span class="msk-live" :class="{ paused }"><i />{{ paused ? labels.paused : labels.live }}</span>
        <button type="button" class="msk-link" :title="labels.refreshHint" :disabled="!!pending" @click="read()">
          <RefreshCw :size="14" aria-hidden="true" />{{ labels.refresh }}
        </button>
      </div>
      <div v-if="history.requests || kind || action" class="msk-facets">
        <div role="group" :aria-label="labels.actionFilter">
          <button
            v-for="option in actions" :key="option" type="button"
            :aria-pressed="action === option" @click="filter(kind, option)"
          >{{ option ? labels[option] : labels.all }}</button>
        </div>
        <select
          :value="kind" :aria-label="labels.kindFilter"
          @change="filter(($event.target as HTMLSelectElement).value, action)"
        >
          <option value="">{{ labels.allKinds }}</option>
          <option v-for="item in kinds" :key="item" :value="item">{{ category(item) }}</option>
        </select>
        <button v-if="kind || action" type="button" class="msk-link" @click="filter('', '')">{{ labels.clear }}</button>
      </div>
    </template>
    <div v-if="failure" class="msk-error" role="alert">
      <span>
        {{ failure.unavailable ? labels.unavailable : labels.error }}
        <template v-if="history && failure.retry !== 'load'">{{ labels.stale }}</template>
      </span>
      <button type="button" class="msk-link" @click="read(failure.retry)">{{ labels.retry }}</button>
    </div>
    <div v-if="history" :aria-busy="!!pending">
      <template v-if="byKind ? groups.length : history.records.length">
        <p class="msk-note">{{ byKind ? labels.groupHint : labels.requestHint }}</p>
        <InsightsRecords
          :by-kind="byKind" :groups="groups" :records="history.records" :selected-kind="kind" :expanded="expanded"
          @toggle="toggle" @drill="view(false, $event)"
        />
        <button
          v-if="!byKind && history.more && !failure" type="button" class="msk-more"
          :disabled="!!pending" @click="read('more')"
        >{{ labels.more }}</button>
      </template>
      <div v-else-if="!failure && pending !== 'load'" class="msk-none">
        <p>{{ kind || action ? labels.noMatch : labels.empty }}</p>
        <button v-if="!kind && !action" type="button" class="msk-link" @click="emit('try-sample')">
          {{ labels.sample }}
        </button>
      </div>
      <div v-if="pending && pending !== 'poll'" class="msk-loading" role="status">{{ labels.loading }}</div>
    </div>
  </section>
</template>

<style scoped>
.insights {
  container-type: inline-size; display: grid; grid-template-columns: minmax(0, 1fr); gap: var(--sp-3);
  min-width: 0; font-size: var(--fs-small); line-height: 1.5; font-variant-numeric: tabular-nums;
  color: var(--fg); overflow-wrap: anywhere;
}
:where(button) {
  background: none; border: none; font: inherit; color: inherit; cursor: pointer;
  padding: 0; min-height: 32px; max-width: 100%;
}
.insights :deep(:focus-visible) { outline: 2px solid var(--brand); outline-offset: 2px; }
.insights :deep(button:disabled) { cursor: default; opacity: .65; }
.msk-card {
  padding: var(--sp-4) var(--sp-5); background: var(--surface);
  border-radius: var(--r-lg); border: 1px solid var(--border);
}
.msk-head, .msk-bar, .msk-error, .msk-facets, .msk-facets > div {
  display: flex; flex-wrap: wrap; align-items: center; gap: var(--sp-2) var(--sp-3);
}
.msk-title { flex: 1 1 18em; min-width: 0; }
h3 { margin: 0; font-weight: 600; font-size: var(--fs-body); }
p { margin: 0; color: var(--fg-2); }
.msk-title p { margin-top: var(--sp-1); }
.msk-seg {
  display: inline-flex; flex-wrap: wrap; padding: 3px; background: var(--surface-2);
  border-radius: var(--r-ctl); align-items: center;
}
.msk-seg button { color: var(--fg-2); padding: 0 var(--sp-3); min-height: 28px; border-radius: var(--r-chip); }
.msk-seg button[aria-pressed=true] { background: var(--surface); box-shadow: var(--shadow-1); color: var(--fg); font-weight: 600; }
.insights .msk-link { display: inline-flex; gap: var(--sp-1); align-items: center; color: var(--brand); }
.msk-link:hover, .msk-more:hover { text-decoration: underline; }
.msk-live { display: inline-flex; align-items: center; gap: var(--sp-1); color: var(--fg-2); }
.msk-live i { width: 6px; height: 6px; background: var(--ok); border-radius: 50%; }
.msk-live.paused i { background: var(--fg-muted); }
.msk-bar .msk-link { margin-inline-start: auto; }
.msk-facets > div { gap: var(--sp-1); }
.msk-facets > div button, select {
  border: 1px solid var(--border-strong); color: var(--fg-2); padding: 0 var(--sp-3);
  border-radius: 50px; min-height: 28px; background: var(--surface); font: inherit;
}
.msk-facets button[aria-pressed=true] {
  color: var(--brand-hover); border-color: var(--brand);
  background: color-mix(in srgb, var(--brand) 8%, var(--surface)); font-weight: 600;
}
.msk-facets button:hover, .msk-seg button:hover { color: var(--brand-hover); background: var(--surface-hover); }
select { max-width: 100%; border-radius: var(--r-ctl); cursor: pointer; }
.msk-note { margin-bottom: var(--sp-2); }
.msk-loading, .msk-none { display: grid; justify-items: center; gap: var(--sp-2); padding: var(--sp-5) 0; color: var(--fg-2); }
.msk-loading span { width: 80%; }
.msk-loading span:last-child { width: 55%; }
.insights .msk-more { display: block; margin: var(--sp-2) auto 0; color: var(--brand); }
.msk-error { color: var(--danger); }
@container (max-width: 450px) {
  .msk-card { padding: var(--sp-3); }
  .msk-head, .msk-bar { justify-content: space-between; gap: var(--sp-2); }
  .msk-title { flex-basis: 100%; }
  .msk-live { order: 1; width: 100%; }
  .msk-seg button { padding-inline: var(--sp-2); }
}
</style>
