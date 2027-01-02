<!-- Adapted from yetone/magpie e004e9c, plugins/redact/page.js and redact.css (MIT). -->
<script setup lang="ts">
import { computed, ref } from 'vue'
import { Monitor, Shield, Sparkles } from 'lucide-vue-next'
import type { MagpieHistory } from '@/api/magpie'
import { useInsightsLabels } from './InsightsLabels'

const props = defineProps<{ summary: MagpieHistory }>()
const { labels, fmt, dayLabel, t } = useInsightsLabels()
const metrics = ['requests', 'warned', 'blocked', 'restored', 'unresolved'] as const
const max = computed(() => Math.max(1, ...props.summary.series.map(d => d.masked)))
const active = ref<number | null>(null)
const current = computed(() => active.value ?? props.summary.series.length - 1)
const detail = computed(() => {
  const d = props.summary.series[current.value]
  return `${dayLabel(d.day)} · ${labels.value.masked} ${fmt(d.masked)} · ${fmt(d.requests)}${labels.value.requests}`
})
function navigate(event: KeyboardEvent) {
  const last = props.summary.series.length - 1
  const values: Record<string, number> = {
    ArrowLeft: current.value - 1, ArrowDown: current.value - 1, Home: 0,
    ArrowRight: current.value + 1, ArrowUp: current.value + 1, End: last,
  }
  if (!Object.hasOwn(values, event.key)) return
  event.preventDefault()
  active.value = Math.max(0, Math.min(last, values[event.key]))
}
</script>

<template>
  <div class="msk-band">
    <div class="msk-nums">
      <div class="msk-num" :class="{ compact: summary.masked >= 10000000 }">{{ fmt(summary.masked) }}</div>
      <div class="msk-unit">{{ labels.masked }}</div>
      <div class="msk-stats">
        <span v-for="key in metrics" :key="key" :class="{ held: summary[key] && (key === 'blocked' || key === 'unresolved') }">
          <b>{{ fmt(summary[key]) }}</b>{{ labels[key] }}
        </span>
      </div>
      <div
        class="msk-days" tabindex="0" role="slider" :aria-label="labels.trend"
        :aria-valuenow="current + 1" aria-valuemin="1" :aria-valuemax="summary.days" :aria-valuetext="detail"
        @keydown="navigate" @focus="active = current" @blur="active = null" @pointerleave="active = null"
      >
        <div class="msk-bars" :class="{ many: summary.days > 7 }">
          <span
            v-for="(d, i) in summary.series" :key="d.day" class="msk-day"
            :class="{ zero: !d.masked, selected: active === i }"
            @pointerenter="active = i" @pointerdown="active = i"
          >
            <i :style="d.masked ? { height: Math.max(8, d.masked * 100 / max) + '%' } : undefined" />
          </span>
        </div>
        <div class="msk-axis">
          <span>{{ dayLabel(summary.series[0].day) }}</span>
          <span>{{ labels.today }}</span>
        </div>
        <span v-if="active !== null" class="msk-ctip" aria-hidden="true">{{ detail }}</span>
      </div>
    </div>
    <figure class="msk-fl" :aria-label="labels.flow">
      <div class="mo-flow" aria-hidden="true">
        <span class="mo-node"><Monitor :size="16" />{{ labels.client }}</span>
        <div class="mo-mid">
          <svg viewBox="0 0 240 102" preserveAspectRatio="none" fill="none">
            <g v-for="i in 15" :key="i" class="mo-th">
              <path
                :d="`M0 ${51 + (i - 8) * 1.5 + i % 3} C60 51 60 ${19 + i * 4} 120 ${19 + i * 4}`"
                :stroke-opacity=".16 + .04 * (i % 4)" vector-effect="non-scaling-stroke"
              />
              <path
                :d="`M120 ${19 + i * 4} C180 ${19 + i * 4} 180 51 240 ${51 + (i - 8) * 1.5}`"
                class="out" vector-effect="non-scaling-stroke"
              />
            </g>
            <path d="M120 0V102" class="mo-tick" />
            <path v-for="i in 7" :key="i" :d="`M117 ${(i - 1) * 17}h6`" class="mo-tick" />
          </svg>
          <span class="msk-hub"><Shield :size="18" /></span>
          <strong>MiraiHub</strong>
        </div>
        <span class="mo-node"><Sparkles :size="16" />{{ t('page.models.vendor.xingchi') }}</span>
      </div>
      <figcaption>{{ labels.caption }}</figcaption>
    </figure>
  </div>
</template>

<style scoped>
.msk-band {
  display: grid; grid-template-columns: minmax(0, 260px) minmax(0, 1fr); align-items: center;
  gap: var(--sp-8); margin-top: var(--sp-4);
}
.msk-num {
  font-size: clamp(28px, 14cqi, 52px); font-weight: 600; letter-spacing: -.035em; line-height: 1;
  overflow-wrap: anywhere; color: var(--fg);
}
.msk-num.compact { font-size: var(--fs-stat); }
.msk-unit { margin-top: var(--sp-1); color: var(--fg-2); }
.msk-stats { display: flex; flex-wrap: wrap; gap: var(--sp-1) var(--sp-3); margin-top: var(--sp-2); color: var(--fg-2); }
.msk-stats b { color: var(--fg); font-weight: 600; margin-inline-end: 3px; }
.held b { color: var(--danger); }
.msk-days { position: relative; margin-top: var(--sp-3); cursor: crosshair; }
.msk-bars { display: flex; gap: var(--sp-1); height: 32px; }
.msk-bars.many { gap: 2px; }
.msk-day { flex: 1 1 0; min-width: 0; display: flex; align-items: end; }
.msk-day i {
  width: 100%; background: color-mix(in srgb, var(--fg) 38%, transparent);
  border-radius: 2px; transform-origin: bottom;
}
.msk-day:last-child i { background: var(--brand); }
.msk-day.zero i { height: 2px; background: var(--border-strong); }
.msk-day.selected i { background: var(--brand-hover); }
.msk-axis { display: flex; justify-content: space-between; margin-top: var(--sp-1); color: var(--fg-muted); }
.msk-axis span:last-child { color: var(--brand); }
.msk-ctip {
  position: absolute; inset-inline: 0; bottom: calc(100% + 4px); z-index: 1; pointer-events: none;
  border-radius: var(--r-ctl); background: var(--surface-raised); color: var(--fg); text-align: center;
  border: 1px solid var(--border-strong); padding: var(--sp-1); box-shadow: var(--shadow-1);
}
.msk-fl { margin: 0; min-width: 0; }
.mo-flow { display: grid; grid-template-columns: 1fr minmax(96px, 3fr) 1fr; align-items: center; gap: var(--sp-2); }
.mo-node { display: flex; align-items: center; gap: var(--sp-2); justify-content: center; }
.mo-node svg {
  box-sizing: content-box; padding: 6px; border: 1px solid var(--border); border-radius: 50%;
  color: var(--fg-2); background: var(--surface);
}
.mo-mid {
  position: relative; height: 102px; display: grid; place-items: center;
  background: radial-gradient(circle, color-mix(in srgb, var(--fg) 12%, transparent) .7px, transparent 1px) 50% 50%/14px 14px;
}
.mo-mid > svg { position: absolute; inset: 0; width: 100%; height: 100%; }
.mo-th path { stroke: var(--fg); stroke-width: .8; }
.mo-th .out, .mo-tick { stroke: var(--brand); stroke-opacity: .55; }
.msk-hub {
  position: relative; display: grid; place-items: center; color: var(--brand); background: var(--surface);
  border: 1px solid var(--brand); border-radius: 50%; width: 32px; height: 32px;
  box-shadow: 0 0 0 4px var(--surface);
}
.mo-mid strong {
  position: absolute; top: 72px; padding: 0 var(--sp-1); font-weight: 600;
  color: var(--brand); background: var(--surface);
}
figcaption { text-align: center; color: var(--fg-2); margin-top: var(--sp-2); }
@container (max-width: 680px) {
  .msk-band { grid-template-columns: minmax(0, 1fr); gap: var(--sp-3); }
}
@container (max-width: 480px) {
  .mo-flow { grid-template-columns: minmax(0, 1fr) minmax(0, 2fr) minmax(0, 1fr); gap: var(--sp-1); }
  .mo-node { flex-direction: column; gap: var(--sp-1); }
}
@media (prefers-reduced-motion: no-preference) {
  .msk-day:not(.zero) i { animation: msk-grow .48s var(--ease-out); }
  .mo-th path { stroke-dasharray: 200 200; animation: msk-draw 1.25s var(--ease-out) backwards; }
  .mo-th .out { animation-delay: .4s; }
  @keyframes msk-draw { from { stroke-dashoffset: 200; } }
  @keyframes msk-grow { from { transform: scaleY(0); } }
}
</style>
