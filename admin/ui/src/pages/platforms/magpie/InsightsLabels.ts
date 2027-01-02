// Adapted from yetone/magpie e004e9c, plugins/redact (MIT).
import { computed } from 'vue'
import { useI18n, type MessageKey } from '@/i18n'

const zh = {
  overview: '脱敏概览', range: '统计范围', week: '7 天', month: '30 天',
  scope: '按北京时间统计有命中的检查。增量、快照和重试可能重复计数，只记录分类和次数。',
  disabled: '星驰脱敏已关闭，以下为所选时段的历史命中。',
  masked: '遮盖次数', requests: '次检查命中', warned: '次警告', blocked: '次拦截',
  restored: '次还原', unresolved: '次未还原',
  trend: '每日遮盖次数和命中检查次数', today: '今天',
  client: '客户端', flow: '客户端 → MiraiHub → 星驰',
  caption: '处理路径示意，拦截的请求不会发往星驰。',
  configure: '配置脱敏', sample: '试用脱敏',
  empty: '这段时间没有命中记录。', noMatch: '没有符合筛选条件的命中记录。',
  loading: '正在加载脱敏记录…', retry: '重试', refresh: '刷新', more: '加载更多',
  unavailable: '脱敏记录库不可用，请检查记录库配置和访问权限。',
  error: '暂时无法读取脱敏记录。', stale: '仍显示上次读取的结果。',
  live: '每 15 秒刷新', paused: '自动刷新已暂停',
  view: '记录视图', requestsView: '按请求', groupsView: '按类别', drill: '查看请求',
  actionFilter: '按处理方式筛选', kindFilter: '按类别筛选', allKinds: '全部类别', all: '全部',
  clear: '清除筛选', requestHint: '筛选只影响下方列表。展开请求可查看该次检查的全部命中。',
  groupHint: '按整个时段的命中次数排序，展开可查看识别来源。',
  finished: '引擎已完成', closed: '会话已关闭', held: '已拦截',
  closedHint: '未收到有效的完成结果。中断前处理过的内容仍会计数。',
  warnHint: '仅警告的规则不遮盖原文。其他规则仍可能拦截整条请求。',
  refreshHint: '刷新后从最新记录开始查看。',
  mode: '保护档位', foundBy: '识别来源', action: '处理方式', count: '命中次数', kind: '类别',
  rule: '内置规则', known: '已识别的内容', word: '词表', yours: '自定义规则',
  mask: '遮盖', warn: '警告', block: '拦截', TERM: '词表', CUSTOM: '自定义规则',
}
const en: typeof zh = {
  overview: 'Masking overview', range: 'Date range', week: '7 days', month: '30 days',
  scope: 'Only matching checks are counted, in Beijing time. Deltas, snapshots and retries can repeat. No original text is recorded.',
  disabled: 'Masking is off for Xingchi. Past matches are shown in Beijing time.',
  masked: 'Masking operations', requests: ' checks with matches', warned: ' warnings', blocked: ' requests blocked',
  restored: ' restored', unresolved: ' unresolved',
  trend: 'Daily masking operations and checks with matches', today: 'Today',
  client: 'Client', flow: 'Client → MiraiHub → Xingchi',
  caption: 'Illustrative path. Blocked requests never reach Xingchi.',
  configure: 'Configure masking', sample: 'Try masking',
  empty: 'No matches in this period.', noMatch: 'No matches for these filters.',
  loading: 'Loading masking history…', retry: 'Retry', refresh: 'Refresh', more: 'Load more',
  unavailable: 'Masking history is unavailable. Check storage settings and permissions.',
  error: 'Could not load masking history.', stale: 'Showing the last available results.',
  live: 'Refreshes every 15 seconds', paused: 'Auto-refresh paused',
  view: 'History view', requestsView: 'By request', groupsView: 'By category', drill: 'View requests',
  actionFilter: 'Filter by action', kindFilter: 'Filter by category', allKinds: 'All categories', all: 'All',
  clear: 'Clear filters', requestHint: 'Filters apply to the list below. Expand a request to see all its matches.',
  groupHint: 'Ranked by matches in the selected period. Expand a category to see how it was detected.',
  finished: 'Engine finished', closed: 'Session closed', held: 'Blocked',
  closedHint: 'No valid completion was received. Counts can include content processed before interruption.',
  warnHint: 'Warn-only rules leave the original text unmasked. Other rules can still block the request.',
  refreshHint: 'Refresh to return to the latest records.',
  mode: 'Protection level', foundBy: 'Detected by', action: 'Action', count: 'Matches', kind: 'Category',
  rule: 'Built-in rule', known: 'Previously seen', word: 'Word list', yours: 'Custom rule',
  mask: 'Mask', warn: 'Warn', block: 'Block', TERM: 'Word list', CUSTOM: 'Custom rule',
}

export function useInsightsLabels() {
  const { t, locale } = useI18n()
  const labels = computed(() => locale.value === 'zh-CN' ? zh : en)
  const number = computed(() => new Intl.NumberFormat(locale.value))
  const date = computed(() => new Intl.DateTimeFormat(locale.value, {
    timeZone: 'Asia/Shanghai', month: 'short', day: 'numeric',
  }))
  const time = computed(() => new Intl.DateTimeFormat(locale.value, {
    timeZone: 'Asia/Shanghai', hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit',
  }))

  function category(kind: string) {
    if (kind === 'CUSTOM' || kind === 'TERM') return labels.value[kind]
    const key = `privacy.kind.${kind}` as MessageKey
    return t(key)
  }

  return {
    labels, category, t,
    fmt: (n: number) => number.value.format(n),
    dayLabel: (day: string) => date.value.format(new Date(day + 'T00:00:00+08:00')),
    clock: (seconds: number) => time.value.format(seconds * 1000),
  }
}
