import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import type { MagpiePolicy } from '@/api/magpie'
import { setLocale } from '@/i18n'
import { copyText } from '@/composables/useCopy'
import { importPolicy, exportPolicy } from '@/pages/platforms/magpie/TransferData'
import Transfer from '@/pages/platforms/magpie/Transfer.vue'

vi.mock('@/composables/useCopy', () => ({ copyText: vi.fn() }))
const kinds = ['API_KEY', 'EMAIL', 'IP']
const draft: MagpiePolicy = {
  mode: 'normal', actions: { EMAIL: 'block' },
  options: {
    words: ['sample-private'], allow: [], shape: true, words_any_case: true, words_whole: false,
    rules: [{ kind: 'CUSTOM_DEMO', prefix: 'test-' }, { kind: 'RE', regex: '(?i)demo[0-9]{4}' }],
  },
}
const settings = {
  ...draft, master: true, enabled: true, revision: 'not-for-export', kinds,
}
const upstream = {
  kind: 'magpie-masking', version: 1, redact: true, personal: true, kinds: {},
  shape: true, anyCase: true, whole: false, actions: draft.actions,
  words: draft.options.words, allow: [], rules: draft.options.rules,
  images: { on: false, strict: false }, model: { on: false, name: '', scores: {} },
}
const local = { kind: 'miraihub-xingchi-masking', version: 1, ...draft }
const from = (source: unknown) => importPolicy(JSON.stringify(source), kinds)
const legacy = (patch: Record<string, unknown>) => from({ ...upstream, ...patch })
const readOptions = (patch: Record<string, unknown>) => from({ ...local, options: { ...draft.options, ...patch } })

describe('Xingchi text policy exchange', () => {
  it('round trips a dedicated v1 policy, omitting all outer settings', () => {
    for (const mode of ['off', 'normal', 'strict'] as const) {
      const json = exportPolicy({ ...settings, mode }, kinds)
      expect(JSON.parse(json)).toEqual({ ...local, mode })
      expect(importPolicy(json, kinds)).toEqual({ ...draft, mode })
    }
    expect(exportPolicy(settings, kinds)).not.toContain('not-for-export')
    expect(() => exportPolicy({ ...settings, actions: { UNKNOWN: 'block' } }, kinds)).toThrow()
  })

  it('maps only the supported Magpie v1 profile combinations', () => {
    expect(from(upstream)).toEqual(draft)
    expect(legacy({ personal: false, off: false })).toEqual({ ...draft, mode: 'off' })
    expect(legacy({ kinds: { serial: true, userhost: false } })).toEqual(draft)
    const strict = { uscc: true, home: true, userhost: true, ip: true, bucket: true }
    expect(legacy({ kinds: strict })).toEqual({ ...draft, mode: 'strict' })
    expect(() => legacy({ kinds: { ...strict, ssn: false } })).toThrow()
    expect(() => legacy({ personal: false, kinds: strict })).toThrow()
  })

  it('rejects unsupported settings, older implicit image masking and action overrides', () => {
    for (const patch of [
      { kind: 'other' }, { version: 2 }, { version: '1' }, { enabled: false },
      { off: true }, { off: null }, { redact: false }, { personal: 'false' },
      { images: undefined }, { images: { on: true, strict: false } }, { images: { on: false, strict: true } },
      { model: { ...upstream.model, on: true } }, { model: { ...upstream.model, scores: { test: 0.5 } } },
      { model: { ...upstream.model, name: 'other' } }, { model: { ...upstream.model, extra: false } },
      { kinds: { home: true } }, { kinds: { note: false } }, { kinds: { home: 0 } },
      { actions: { API_KEY: 'mask' } }, { actions: { OTHER: 'warn' } }, { actions: { TERM: 'block' } },
      { actions: null }, { rules: {} }, { anyCase: undefined }, { allow: null },
    ]) expect(() => legacy(patch)).toThrow()
  })

  it('rejects malformed entries without trimming, dropping, or silently merging anything', () => {
    for (const patch of [
      { words: ['', 'x'] }, { words: [' name'] }, { allow: ['bad\tvalue'] }, { words: ['a', 'a'] },
      { words: Array.from({ length: 129 }, (_, i) => 'n' + i) }, { allow: ['汉'.repeat(129)] },
      { allow: [5] }, { words: ['\ud800'] }, { words_any_case: 1 }, { shape: null }, { unknown: false },
      { rules: [{ kind: 'DEMO_', prefix: 'abc' }] }, { rules: [{ kind: 'x', prefix: 'abc' }] },
      { rules: [{ kind: 'X', prefix: '汉'.repeat(22) }] }, { rules: [{ kind: 'X', regex: '汉'.repeat(101) }] },
      { rules: [{ kind: 'X', prefix: 'word-', regex: 'x' }] }, { rules: [{ kind: 'X', regex: '', extra: 1 }] },
      { rules: [{ kind: 'X', regex: 'abc ' }] }, { rules: [{ kind: 'X', regex: 'abc', extra: 1 }] },
      { rules: [{ kind: 'X', prefix: 'word-' }, { prefix: 'word-', kind: 'X' }] },
      { rules: Array.from({ length: 33 }, (_, i) => ({ kind: 'X', prefix: 'abc' + i })) },
    ]) expect(() => readOptions(patch)).toThrow()
    for (const patch of [{ mode: 'debug' }, { enabled: true }, { master: false }, { revision: '' }, { actions: [] }]) {
      expect(() => from({ ...local, ...patch })).toThrow()
    }
  })

  it('rejects duplicate JSON object keys even with escapes, but accepts repeated field names in distinct objects', () => {
    const raw = JSON.stringify(local)
    expect(() => importPolicy(raw.replace('"mode":', '"mode":"strict","mode":'), kinds)).toThrow()
    expect(() => importPolicy(raw.replace('"EMAIL":', '"\\u0045MAIL":"warn","EMAIL":'), kinds)).toThrow()
    expect(() => importPolicy(raw.replace('"prefix":', '"prefix":"abc","prefix":'), kinds)).toThrow()
    expect(() => importPolicy(raw + ' '.repeat(300000), kinds)).toThrow()
    expect(readOptions({ words: ['{"a":true, "a":false}'] }).options.words).toHaveLength(1)
  })
})

let wrapper: VueWrapper
function open() { wrapper = mount(Transfer, { props: { policy: settings, kinds } }) }
function button(label: string) {
  const found = wrapper.findAll('button').find(node => node.text() === label)
  if (!found) throw new Error('Missing button ' + label)
  return found
}
async function paste(value: string) {
  await wrapper.get('textarea').trigger('paste', { clipboardData: { getData: () => value } })
}
async function upload(size: number, arrayBuffer: () => Promise<ArrayBuffer>) {
  const file = wrapper.get('input[type=file]')
  Object.defineProperty(file.element, 'files', { configurable: true, value: [{ size, arrayBuffer }] })
  await file.trigger('change')
  await flushPromises()
}
describe('Transfer editor', () => {
  beforeEach(async () => {
    await setLocale('zh-CN')
    vi.mocked(copyText).mockReset().mockResolvedValue(true)
    open()
  })
  afterEach(async () => {
    wrapper.unmount()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    vi.useRealTimers()
    await setLocale('zh-CN')
  })

  it('warns before copying plain text and never exports revision, switch or history data', async () => {
    const writes = vi.spyOn(Storage.prototype, 'setItem')
    expect(wrapper.get('.mp-export-warning').text()).toContain('明文词表')
    await button('导出配置').trigger('click')
    expect(wrapper.text()).toContain('明文')
    expect(copyText).not.toHaveBeenCalled()
    expect(wrapper.html()).not.toContain('sample-private')
    await button('复制明文 JSON').trigger('click')
    await flushPromises()
    expect(JSON.parse(vi.mocked(copyText).mock.calls[0][0])).toEqual(local)
    expect(writes).not.toHaveBeenCalled()
    expect(wrapper.emitted('apply')).toBeUndefined()
  })

  it('requires explicit approval of warnings or exceptions, resetting it for every replacement', async () => {
    await button('导入配置').trigger('click')
    const source = JSON.stringify({ ...upstream, actions: { IP: 'warn' } })
    await paste(source)
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([true])
    expect(wrapper.html()).not.toContain('sample-private')
    expect(wrapper.get('textarea').element.value).not.toContain('sample-private')
    expect(wrapper.text()).toContain('警告')
    expect(button('替换草稿').attributes('disabled')).toBeDefined()
    await wrapper.get('input[type=checkbox]').setValue(true)
    expect(button('替换草稿').attributes('disabled')).toBeUndefined()
    await paste(JSON.stringify({ ...upstream, allow: ['sample-exception'] }))
    expect(wrapper.html()).not.toContain('sample-exception')
    expect(button('替换草稿').attributes('disabled')).toBeDefined()
    await wrapper.get('input[type=checkbox]').setValue(true)
    await button('替换草稿').trigger('click')
    expect(wrapper.emitted('apply')).toEqual([[{ ...draft, options: { ...draft.options, allow: ['sample-exception'] } }]])
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([false])
    expect(wrapper.find('textarea').exists()).toBe(false)
  })

  it('accepts UTF-8 JSON files after size and encoding checks and discards late reads after cancellation', async () => {
    await button('导入配置').trigger('click')
    const read = vi.fn()
    await upload(256 * 1024 + 1, read)
    expect(read).not.toHaveBeenCalled()
    expect(wrapper.get('[role=alert]').text()).toContain('256 KiB')
    await upload(2, async () => new Uint8Array([0xff, 0xfe]).buffer)
    expect(wrapper.get('[role=alert]').text()).toContain('UTF-8')
    const bytes = new TextEncoder().encode(JSON.stringify(local)).buffer
    let complete!: (data: ArrayBuffer) => void
    await upload(bytes.byteLength, () => new Promise(resolve => { complete = resolve }))
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([true])
    await button('取消').trigger('click')
    await button('导入配置').trigger('click')
    complete(bytes)
    await flushPromises()
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([false])
    expect(button('替换草稿').attributes('disabled')).toBeDefined()
    await upload(bytes.byteLength, async () => bytes)
    expect(wrapper.html()).not.toContain('sample-private')
    await button('替换草稿').trigger('click')
    expect(wrapper.emitted('apply')).toEqual([[draft]])
  })

  it('revokes object URLs after downloading a standalone profile without touching the clipboard', async () => {
    vi.useFakeTimers()
    const url = 'blob:mock'
    const createObjectURL = vi.fn().mockReturnValue(url)
    const revokeObjectURL = vi.fn()
    vi.stubGlobal('URL', { createObjectURL, revokeObjectURL })
    let filename = ''
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      filename = this.download
    })
    await button('导出配置').trigger('click')
    await button('下载明文 JSON').trigger('click')
    expect(filename).toBe('miraihub-xingchi-masking-v1.json')
    const blob = createObjectURL.mock.calls[0][0] as Blob
    expect(blob.type).toBe('application/json')
    expect(blob.size).toBe(new TextEncoder().encode(exportPolicy(settings, kinds)).length)
    await vi.runAllTimersAsync()
    expect(revokeObjectURL).toHaveBeenCalledWith(url)
    expect(copyText).not.toHaveBeenCalled()
  })

  it('requires approval for a lower protection level and invalidates previews when the source draft changes', async () => {
    await button('导入配置').trigger('click')
    await paste(JSON.stringify({ ...local, mode: 'off' }))
    expect(wrapper.text()).toContain('低于')
    expect(button('替换草稿').attributes('disabled')).toBeDefined()
    await wrapper.get('input[type=checkbox]').setValue(true)
    await wrapper.setProps({ policy: { ...draft, mode: 'strict' } })
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([false])
    expect(wrapper.find('input[type=checkbox]').exists()).toBe(false)
    expect(wrapper.emitted('apply')).toBeUndefined()
  })

  it('clears pending state before notifying the parent and when unmounted with a pending preview', async () => {
    await button('导入配置').trigger('click')
    await paste(JSON.stringify(local))
    const pending: boolean[] = []
    await wrapper.setProps({ onEditing: (active: boolean) => pending.push(active) })
    await button('替换草稿').trigger('click')
    expect(pending).toEqual([false])
    await button('导入配置').trigger('click')
    await paste(JSON.stringify(local))
    wrapper.unmount()
    expect(pending).toEqual([false, true, false])
    open()
  })

  it('handles clipboard failures without logging or reflecting the original exception', async () => {
    vi.mocked(copyText).mockRejectedValueOnce(new Error('private clipboard error'))
    await button('导出配置').trigger('click')
    await button('复制明文 JSON').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role=alert]').text()).toContain('复制失败')
    expect(wrapper.html()).not.toContain('private clipboard error')
  })

  it('clears invalid input without reflecting any raw error, and disables changes when saving', async () => {
    await button('导入配置').trigger('click')
    await paste(JSON.stringify({ ...local, words: ['private-with-error'] }))
    expect(wrapper.find('[role=alert]').exists()).toBe(true)
    expect(wrapper.html()).not.toContain('private-with-error')
    expect(wrapper.emitted('apply')).toBeUndefined()
    await paste(JSON.stringify(local))
    await wrapper.setProps({ disabled: true })
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([false])
    expect(wrapper.emitted('apply')).toBeUndefined()
    await setLocale('en-US')
    expect(wrapper.text()).toContain('Import settings')
  })
})
