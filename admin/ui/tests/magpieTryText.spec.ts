import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'
import { tryMagpie, type MagpiePolicy, type MagpieTrial } from '@/api/magpie'
import { setLocale } from '@/i18n'
import TryText from '@/pages/platforms/magpie/TryText.vue'

vi.mock('@/api/magpie', () => ({ tryMagpie: vi.fn() }))
const submit = vi.mocked(tryMagpie)
const matched: MagpieTrial = {
  after: '{{TERM_abcdefgh}} <b>sample</b>', blocked: false, roundtrip: true, restored: 2, unresolved: 0,
  hits: [{ kind: 'TERM', by: 'word', action: 'mask', count: 2 }],
}
const empty = { ...matched, after: 'fixture', hits: [], restored: 0 }
let wrapper: VueWrapper
let policy: MagpiePolicy
function open(disabled = false) {
  policy = reactive<MagpiePolicy>({
    mode: 'off', actions: { EMAIL: 'warn' },
    options: { words: ['fixture'], allow: [], shape: false, words_any_case: true, words_whole: false, rules: [] },
  })
  wrapper = mount(TryText, { props: { policy, disabled } })
}
function button(text: string) {
  const found = wrapper.findAll('button').find(el => el.text() === text)
  if (!found) throw new Error('Missing button ' + text)
  return found
}
const input = () => wrapper.get('textarea')
async function run(text = 'fixture') {
  await input().setValue(text)
  await button('试用脱敏').trigger('click')
  await flushPromises()
}
beforeEach(async () => {
  await setLocale('zh-CN')
  submit.mockReset().mockResolvedValue(matched)
})
afterEach(async () => {
  wrapper.unmount()
  vi.restoreAllMocks()
  await setLocale('zh-CN')
})

describe('Magpie trial', () => {
  it('uses the current draft only on explicit submission and clears local text and results', async () => {
    const writes = vi.spyOn(Storage.prototype, 'setItem')
    const url = window.location.href
    open()
    expect(wrapper.text()).toContain('MiraiHub 管理服务器')
    expect(wrapper.text()).toContain('不会发给星驰')
    expect(wrapper.text()).toContain('虚构')
    expect(wrapper.text()).toContain('日志')
    expect(wrapper.text()).toContain('本地存储')
    expect(input().attributes('autocomplete')).toBe('off')
    expect(input().attributes('spellcheck')).toBe('false')
    await button('填入示例').trigger('click')
    expect(input().element.value).not.toBe('')
    await input().setValue('  fixture\nfixture  ')
    expect(submit).not.toHaveBeenCalled()
    await button('试用脱敏').trigger('click')
    await flushPromises()
    expect(submit).toHaveBeenCalledWith(policy, '  fixture\nfixture  ', expect.any(AbortSignal))
    expect(wrapper.get('mark').text()).toBe('{{TERM_abcdefgh}}')
    expect(wrapper.text()).toContain('<b>sample</b>')
    expect(wrapper.find('pre b').exists()).toBe(false)
    expect(wrapper.get('tbody').text()).toContain('词表')
    expect(wrapper.text()).toContain('还原验证通过')
    expect(wrapper.text()).toContain('2次还原')
    expect(writes).not.toHaveBeenCalled()
    expect(window.location.href).toBe(url)
    await button('清空').trigger('click')
    expect(input().element.value).toBe('')
    expect(wrapper.find('tbody').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('sample')
  })

  it('rejects blank, disabled and oversized submissions and counts Unicode code points', async () => {
    open(true)
    await run()
    expect(submit).not.toHaveBeenCalled()
    await wrapper.setProps({ disabled: false })
    await run(' \t\n')
    await run('界'.repeat(8193))
    expect(wrapper.get('[role="alert"]').text()).toContain('8192')
    expect(submit).not.toHaveBeenCalled()
    await run('🐦'.repeat(8192))
    expect(submit).toHaveBeenCalledTimes(1)
    expect(input().attributes('aria-invalid')).not.toBe('true')
  })

  it('displays warning and unresolved counts, switches languages and never renders blocked output', async () => {
    submit.mockResolvedValueOnce({
      ...matched, roundtrip: false, unresolved: 1,
      hits: [...matched.hits, { kind: 'EMAIL', by: 'rule', action: 'warn', count: 1 }],
    }).mockResolvedValueOnce({
      ...empty, blocked: true, roundtrip: false, after: 'must-not-render',
      hits: [{ kind: 'CUSTOM', by: 'yours', action: 'block', count: 1 }],
    })
    open()
    await run()
    expect(wrapper.text()).toContain('仅警告')
    expect(wrapper.text()).toContain('还原验证未通过')
    expect(wrapper.text()).toContain('1次未还原')
    await setLocale('en-US')
    expect(wrapper.text()).toContain('Built-in rule')
    expect(wrapper.text()).toContain('Email address')
    expect(wrapper.text()).toContain('Warn')
    expect(submit).toHaveBeenCalledTimes(1)
    await button('Try masking').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Blocked')
    expect(wrapper.text()).toContain('Custom rule')
    expect(wrapper.html()).not.toContain('must-not-render')
    expect(wrapper.find('pre').exists()).toBe(false)
  })

  it('invalidates results on edits, nested draft changes, clear and late responses', async () => {
    let finish!: (result: MagpieTrial) => void
    submit.mockReturnValueOnce(new Promise(resolve => { finish = resolve })).mockResolvedValueOnce(empty)
    open()
    await run()
    const signal = submit.mock.calls[0][2]
    await input().setValue('second')
    expect(signal?.aborted).toBe(true)
    await run('second')
    expect(wrapper.text()).toContain('未命中')
    finish(matched)
    await flushPromises()
    expect(wrapper.find('mark').exists()).toBe(false)
    policy.options.rules.push({ kind: 'CUSTOM', prefix: 'ACB_' })
    await nextTick()
    expect(wrapper.find('pre').exists()).toBe(false)
    await run('third')
    expect(wrapper.find('mark').exists()).toBe(true)
    await input().setValue('fourth')
    expect(wrapper.find('mark').exists()).toBe(false)
  })

  it('aborts a pending trial on cancellation, policy change, clear and unmount', async () => {
    submit.mockImplementation(() => new Promise(() => {}))
    open()
    await run()
    await button('取消').trigger('click')
    expect(submit.mock.calls[0][2]?.aborted).toBe(true)
    await run()
    policy.actions.EMAIL = 'block'
    await nextTick()
    expect(submit.mock.calls[1][2]?.aborted).toBe(true)
    await run()
    await button('清空').trigger('click')
    expect(submit.mock.calls[2][2]?.aborted).toBe(true)
    await run()
    await wrapper.setProps({ disabled: true })
    expect(submit.mock.calls[3][2]?.aborted).toBe(true)
    await wrapper.setProps({ disabled: false })
    await run()
    wrapper.unmount()
    expect(submit.mock.calls[4][2]?.aborted).toBe(true)
  })

  it('ignores late failures, disallows concurrent submissions and explains a warning without masks', async () => {
    let fail!: () => void
    submit.mockReturnValueOnce(new Promise((_, reject) => { fail = reject }))
      .mockResolvedValueOnce({
        ...empty, hits: [{ kind: 'EMAIL', by: 'known', action: 'warn', count: 1 }],
      })
    open()
    await run()
    await button('试用脱敏').trigger('click')
    expect(submit).toHaveBeenCalledTimes(1)
    await button('取消').trigger('click')
    await run('another fixture')
    fail()
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('已识别的内容')
    expect(wrapper.text()).toContain('仅警告')
    expect(wrapper.text()).toContain('没有需要还原的内容')
    expect(wrapper.text()).not.toContain('还原验证通过')
  })

  it('rejects malformed results, discards error detail and can retry', async () => {
    submit.mockRejectedValueOnce(new Error('private-detail'))
      .mockResolvedValueOnce({ ...matched, hits: [{ ...matched.hits[0], kind: 'private-detail' }] })
      .mockResolvedValueOnce(empty)
    open()
    for (let i = 0; i < 2; i++) {
      await run()
      expect(wrapper.get('[role="alert"]').text()).toContain('失败')
      expect(wrapper.html()).not.toContain('private-detail')
      expect(wrapper.find('mark').exists()).toBe(false)
    }
    await run()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('未命中')
  })

  it('uses a neutral category for private custom rule names', async () => {
    submit.mockResolvedValueOnce({
      ...matched, after: 'fictional-shaped-key',
      hits: [{ kind: 'DEMO_PRIVATE_LABEL', by: 'yours', action: 'mask', count: 2 }],
    })
    open()
    await run()
    expect(wrapper.get('tbody').text()).toContain('自定义规则')
    expect(wrapper.html()).not.toContain('DEMO_PRIVATE_LABEL')
  })
})
