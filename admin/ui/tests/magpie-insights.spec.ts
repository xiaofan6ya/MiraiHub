import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { getMagpieHistory, type MagpieHistory, type MagpieRecord } from '@/api/magpie'
import { setLocale } from '@/i18n'
import Insights from '@/pages/platforms/magpie/Insights.vue'

vi.mock('@/api/magpie', () => ({ getMagpieHistory: vi.fn() }))
const history = vi.mocked(getMagpieHistory)
const first: MagpieRecord = {
  id: 20, at: Date.parse('2026-12-27T16:01:00Z') / 1000,
  mode: 'strict', result: 'finished', restored: 1, unresolved: 0,
  hits: [
    { kind: 'API_KEY', by: 'rule', action: 'mask', count: 4 },
    { kind: 'API_KEY', by: 'known', action: 'mask', count: 1 },
    { kind: 'TERM', by: 'word', action: 'warn', count: 1 },
  ],
}
const older: MagpieRecord = {
  id: 19, at: first.at - 120, mode: 'off', result: 'blocked', restored: 0, unresolved: 0,
  hits: [{ kind: 'CUSTOM', by: 'yours', action: 'block', count: 2 }],
}

function data(days: 7 | 30 = 7): MagpieHistory {
  return {
    days, masked: 5, requests: 2, warned: 1, blocked: 1, restored: 1, unresolved: 0,
    series: Array.from({ length: days }, (_, i) => ({
      day: new Date(Date.UTC(2026, 11, 29 - days + i)).toISOString().slice(0, 10),
      requests: i >= days - 2 ? 1 : 0, masked: i === days - 1 ? 5 : 0,
    })),
    groups: [...first.hits, ...older.hits], records: [first, older], more: false,
  }
}

let wrapper: VueWrapper
function open(enabled = true) {
  wrapper = mount(Insights, { props: { enabled } })
}
function button(label: string) {
  const found = wrapper.findAll('button').find(b => b.text() === label)
  if (!found) throw new Error('Missing button ' + label)
  return found
}
const rows = () => wrapper.findAll('button[aria-expanded]')
beforeEach(async () => {
  await setLocale('zh-CN')
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  history.mockReset().mockResolvedValue(data())
})
afterEach(async () => {
  wrapper.unmount()
  vi.restoreAllMocks()
  vi.useRealTimers()
  await setLocale('zh-CN')
})

describe('Magpie masking history', () => {
  it('uses Beijing day boundaries, separates blocked records from hits and exposes only counts', async () => {
    const page = data()
    page.records[0] = Object.assign({ ...first }, { value: 'synthetic-nonpublic' })
    history.mockResolvedValueOnce(page)
    const writes = vi.spyOn(Storage.prototype, 'setItem')
    open()
    expect(wrapper.get('[role="status"]').text()).toContain('加载')
    await flushPromises()
    expect(history).toHaveBeenCalledWith({ days: 7 }, expect.any(AbortSignal))
    expect(wrapper.get('.msk-num').text()).toBe('5')
    expect(wrapper.get('.msk-stats').text()).toContain('1次拦截')
    expect(wrapper.findAll('.msk-day')).toHaveLength(7)
    expect(wrapper.findAll('.msk-gday')).toHaveLength(2)
    expect(rows()[0].text()).toContain('00:01:00')
    expect(rows()[1].text()).toContain('23:59:00')
    expect(rows()[0].text()).toContain('API 密钥')
    expect(rows()[0].text()).toContain('×5')
    expect(rows()[1].text()).toContain('已拦截')
    await rows()[0].trigger('click')
    expect(rows()[0].attributes('aria-expanded')).toBe('true')
    expect(wrapper.text()).toContain('词表')
    expect(wrapper.text()).toContain('已识别')
    expect(wrapper.html()).not.toContain('synthetic-nonpublic')
    expect(writes).not.toHaveBeenCalled()
    await setLocale('en-US')
    expect(wrapper.text()).toContain('By category')
    expect(wrapper.text()).toContain('Word list')
    expect(wrapper.text()).toContain('Custom rule')
    expect(history).toHaveBeenCalledTimes(1)
  })

  it('uses the whole-period totals for groups, then drills into requests with both filters', async () => {
    history.mockResolvedValueOnce({ ...data(), records: [older], more: true })
    open()
    await flushPromises()
    await button('按类别').trigger('click')
    expect(rows()).toHaveLength(3)
    expect(rows()[0].text()).toContain('API 密钥')
    expect(rows()[0].text()).toContain('5')
    await rows()[0].trigger('click')
    expect(wrapper.text()).toContain('内置规则')
    await button('查看请求').trigger('click')
    await flushPromises()
    expect(history.mock.calls.at(-1)?.[0]).toEqual({ days: 7, kind: 'API_KEY' })
    history.mockResolvedValueOnce({ ...data(), records: [] })
    await button('警告').trigger('click')
    await flushPromises()
    expect(history.mock.calls.at(-1)?.[0]).toEqual({ days: 7, kind: 'API_KEY', action: 'warn' })
    expect(wrapper.text()).toContain('没有符合筛选条件')
    expect(wrapper.get('.msk-num').text()).toBe('5')
    await button('清除筛选').trigger('click')
    await flushPromises()
    expect(history.mock.calls.at(-1)?.[0]).toEqual({ days: 7 })
  })

  it('supersedes a stale range, including a late response after abort', async () => {
    let deliver!: (value: MagpieHistory) => void
    history.mockReturnValueOnce(new Promise(resolve => { deliver = resolve }))
      .mockResolvedValueOnce(data(30))
    open()
    const signal = history.mock.calls[0][1]
    await button('30 天').trigger('click')
    await flushPromises()
    expect(signal?.aborted).toBe(true)
    expect(history.mock.calls[1][0]).toEqual({ days: 30 })
    deliver(data())
    await flushPromises()
    expect(wrapper.findAll('.msk-day')).toHaveLength(30)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('preserves expanded rows and loaded pages, retries the same cursor after failure', async () => {
    history.mockResolvedValueOnce({ ...data(), records: [first], more: true })
      .mockRejectedValueOnce(new Error('synthetic-nonpublic'))
      .mockResolvedValueOnce({ ...data(), records: [older] })
    open()
    await flushPromises()
    await rows()[0].trigger('click')
    await vi.advanceTimersByTimeAsync(15000)
    expect(history).toHaveBeenCalledTimes(1)
    await button('加载更多').trigger('click')
    await flushPromises()
    expect(history.mock.calls[1][0]).toEqual({ days: 7, before: 20 })
    expect(wrapper.get('[role="alert"]').text()).not.toContain('synthetic-nonpublic')
    expect(rows()[0].attributes('aria-expanded')).toBe('true')
    await button('重试').trigger('click')
    await flushPromises()
    expect(history.mock.calls[2][0]).toEqual({ days: 7, before: 20 })
    expect(rows()).toHaveLength(2)
    expect(rows()[0].attributes('aria-expanded')).toBe('true')
    await rows()[0].trigger('click')
    await vi.advanceTimersByTimeAsync(30000)
    expect(history).toHaveBeenCalledTimes(3)
    await button('刷新').trigger('click')
    await flushPromises()
    expect(history.mock.calls.at(-1)?.[0]).toEqual({ days: 7 })
  })

  it('polls only while visible, aborts in-flight work and stops on unmount', async () => {
    open()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(15000)
    expect(history).toHaveBeenCalledTimes(2)
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(30000)
    expect(history).toHaveBeenCalledTimes(2)
    history.mockReturnValueOnce(new Promise(() => {}))
    hidden.mockReturnValue(false)
    document.dispatchEvent(new Event('visibilitychange'))
    expect(history).toHaveBeenCalledTimes(3)
    wrapper.unmount()
    expect(history.mock.calls[2][1]?.aborted).toBe(true)
    await vi.advanceTimersByTimeAsync(30000)
    expect(history).toHaveBeenCalledTimes(3)
  })

  it('keeps unavailable storage separate from zero hits and exposes setup and trial actions', async () => {
    const empty = data()
    history.mockRejectedValueOnce({ status: 503, message: 'synthetic-nonpublic' })
      .mockResolvedValueOnce({
        ...empty, requests: 0, masked: 0, warned: 0, blocked: 0, restored: 0, groups: [], records: [],
        series: empty.series.map(d => ({ ...d, masked: 0, requests: 0 })),
      })
    open(false)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('记录库')
    expect(wrapper.text()).not.toContain('synthetic-nonpublic')
    expect(wrapper.find('.msk-num').exists()).toBe(false)
    await button('重试').trigger('click')
    await flushPromises()
    expect(wrapper.get('.msk-num').text()).toBe('0')
    expect(wrapper.text()).toContain('脱敏已关闭')
    await button('配置脱敏').trigger('click')
    await button('试用脱敏').trigger('click')
    expect(wrapper.emitted('configure')).toHaveLength(1)
    expect(wrapper.emitted('try-sample')).toHaveLength(1)
  })

  it('uses arrow keys and Home/End to inspect daily counts without changing the filters', async () => {
    open()
    await flushPromises()
    const chart = wrapper.get('[role="slider"]')
    await chart.trigger('focus')
    expect(chart.attributes('aria-valuetext')).toContain('遮盖次数 5')
    await chart.trigger('keydown', { key: 'ArrowLeft' })
    expect(chart.attributes('aria-valuetext')).toContain('遮盖次数 0')
    expect(chart.attributes('aria-valuetext')).toContain('1次检查命中')
    await chart.trigger('keydown', { key: 'Home' })
    await chart.trigger('keydown', { key: 'ArrowLeft' })
    expect(chart.attributes('aria-valuenow')).toBe('1')
    await chart.trigger('keydown', { key: 'End' })
    expect(chart.attributes('aria-valuenow')).toBe('7')
    await chart.trigger('blur')
    expect(wrapper.find('.msk-ctip').exists()).toBe(false)
    expect(history).toHaveBeenCalledTimes(1)
  })

  it('keeps the current row open if an earlier background refresh arrives late', async () => {
    let deliver!: (value: MagpieHistory) => void
    history.mockReturnValueOnce(Promise.resolve(data()))
      .mockReturnValueOnce(new Promise(resolve => { deliver = resolve }))
    open()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(15000)
    await rows()[0].trigger('click')
    expect(history.mock.calls[1][1]?.aborted).toBe(true)
    deliver({ ...data(), records: [older] })
    await flushPromises()
    expect(rows()).toHaveLength(2)
    expect(rows()[0].attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('table').exists()).toBe(true)
  })

  it('applies both filters to category counts and keeps the entire request in its details', async () => {
    const page = data()
    const custom = { ...older.hits[0], action: 'warn' as const, count: 3 }
    page.groups.push(custom)
    page.records = [{ ...older, result: 'closed', hits: [custom, first.hits[0]], unresolved: 2 }]
    history.mockResolvedValue(page)
    open()
    await flushPromises()
    await wrapper.get('select').setValue('CUSTOM')
    await button('警告').trigger('click')
    await flushPromises()
    expect(history.mock.calls.at(-1)?.[0]).toEqual({ days: 7, kind: 'CUSTOM', action: 'warn' })
    expect(rows()[0].text()).toContain('会话已关闭')
    await rows()[0].trigger('click')
    expect(wrapper.get('table').text()).toContain('API 密钥')
    expect(wrapper.get('.msk-meta').text()).toContain('2次未还原')
    expect(wrapper.text()).toContain('未收到有效的完成结果')
    expect(wrapper.text()).toContain('不遮盖原文')
    await button('按类别').trigger('click')
    expect(rows()).toHaveLength(1)
    expect(rows()[0].get('.msk-n').text()).toContain('3')
    expect(rows()[0].text()).not.toContain('拦截')
    expect(wrapper.get('.msk-num').text()).toBe('5')
  })

  it('fails closed on unknown categories and invalid numeric fields', async () => {
    history.mockResolvedValueOnce({ ...data(), groups: [{ ...first.hits[0], kind: 'SYNTHETIC_LABEL' }] })
      .mockResolvedValueOnce({ ...data(), masked: -1 })
    open()
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    expect(wrapper.html()).not.toContain('SYNTHETIC_LABEL')
    await button('重试').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    expect(wrapper.find('.msk-num').exists()).toBe(false)
  })
})
