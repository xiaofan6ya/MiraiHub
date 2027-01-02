import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import type { PrivacyActions, PrivacyMode } from '@/api/plugins'
import { setLocale } from '@/i18n'
import Actions from '@/pages/platforms/magpie/Actions.vue'

const confirm = vi.hoisted(() => vi.fn())
vi.mock('@/composables/useConfirm', () => ({ useConfirm: () => confirm }))

let wrapper: VueWrapper
const kinds = ['IP', 'BIRTHDAY', 'WALLET_KEY', 'PASSWORD', 'EMAIL', 'API_KEY', 'USERNAME']

function open(modelValue: PrivacyActions = {}, mode: PrivacyMode = 'normal') {
  wrapper = mount(Actions, {
    props: {
      modelValue, mode, kinds,
      'onUpdate:modelValue': (next: PrivacyActions) => void wrapper.setProps({ modelValue: next }),
    },
  })
}
const row = (kind: string) => wrapper.get('[data-kind="' + kind + '"]')
const choice = (kind: string, action: string) => row(kind).get('button[data-action="' + action + '"]')
const search = () => wrapper.get('input[type="search"]')

beforeEach(async () => {
  await setLocale('zh-CN')
  confirm.mockReset().mockResolvedValue(false)
})
afterEach(async () => {
  wrapper?.unmount()
  vi.restoreAllMocks()
  await setLocale('zh-CN')
})

describe('Magpie category actions', () => {
  it('shows only offered categories grouped by coverage, with inactive rules still editable', async () => {
    open({ IP: 'block' })
    expect(wrapper.findAll('[data-kind]')).toHaveLength(kinds.length)
    expect(wrapper.findAll('[data-level]').map(g => g.attributes('data-level'))).toEqual(['off', 'normal', 'strict'])
    expect(wrapper.get('[data-level="off"]').findAll('[data-kind]').map(r => r.attributes('data-kind')))
      .toEqual(['API_KEY', 'PASSWORD', 'WALLET_KEY'])
    expect(wrapper.get('[data-level="normal"]').text()).toContain('邮箱')
    expect(wrapper.get('[data-level="strict"]').text()).toContain('当前档位未启用')
    expect(choice('IP', 'block').attributes('aria-pressed')).toBe('true')
    expect(choice('IP', 'mask').attributes('disabled')).toBeUndefined()
    expect(choice('EMAIL', 'mask').attributes('aria-pressed')).toBe('true')
    expect(wrapper.text()).toContain('保存后生效')
    await wrapper.setProps({ mode: 'strict' })
    expect(wrapper.text()).not.toContain('当前档位未启用')
    await wrapper.setProps({ mode: 'off' })
    expect(wrapper.get('[data-level="normal"]').text()).toContain('当前档位未启用')
    expect(wrapper.get('[data-level="off"]').text()).not.toContain('当前档位未启用')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
  })

  it('confirms upstream plaintext before staging a warning and leaves the original draft untouched', async () => {
    const original: PrivacyActions = { EMAIL: 'block', IP: 'block' }
    const writes = vi.spyOn(Storage.prototype, 'setItem')
    open(original)
    await choice('EMAIL', 'warn').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledWith(expect.objectContaining({
      title: '允许原样发送邮箱？', message: expect.stringContaining('原样发送给上游'),
      okText: '确认原样发送', danger: true,
    }))
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    expect(choice('EMAIL', 'block').attributes('aria-pressed')).toBe('true')
    confirm.mockResolvedValue(true)
    await choice('EMAIL', 'warn').trigger('click')
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')).toEqual([[{ EMAIL: 'warn', IP: 'block' }]])
    expect(wrapper.text()).toContain('1 类警告放行')
    await choice('EMAIL', 'warn').trigger('click')
    expect(confirm).toHaveBeenCalledTimes(2)
    expect(original).toEqual({ EMAIL: 'block', IP: 'block' })
    expect(writes).not.toHaveBeenCalled()
  })

  it('emits sparse replacements for mask, block and reset, including rules outside the search', async () => {
    open({ IP: 'warn', PASSWORD: 'block' })
    await choice('EMAIL', 'block').trigger('click')
    await choice('PASSWORD', 'mask').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([{ EMAIL: 'block', IP: 'warn' }])
    await search().setValue('邮箱')
    await wrapper.get('button[data-reset]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([{}])
    expect(wrapper.get('button[data-reset]').attributes('disabled')).toBeDefined()
    expect(confirm).not.toHaveBeenCalled()
  })

  it('discards a late confirmation when the draft changes or saving starts', async () => {
    open()
    for (const prop of [{ modelValue: { IP: 'block' as const } }, { disabled: true }]) {
      let approve!: (v: boolean) => void
      confirm.mockReturnValueOnce(new Promise<boolean>(resolve => { approve = resolve }))
      await choice('EMAIL', 'warn').trigger('click')
      expect(choice('PASSWORD', 'block').attributes('disabled')).toBeDefined()
      expect(wrapper.emitted('update:modelValue')).toBeUndefined()
      await wrapper.setProps(prop)
      approve(true)
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    }
    expect(wrapper.get('button[data-reset]').attributes('disabled')).toBeDefined()
    expect(choice('IP', 'warn').attributes('disabled')).toBeDefined()
  })

  it('filters by translated name or code and adapts to a locale change', async () => {
    open()
    await search().setValue('  pAsSwOrD ')
    expect(wrapper.findAll('[data-kind]')).toHaveLength(1)
    expect(row('PASSWORD').text()).toContain('密码')
    await search().setValue('no such rule')
    expect(wrapper.get('[role=status]').text()).toContain('没有匹配的类别')
    await wrapper.get('button[aria-label="清除搜索"]').trigger('click')
    expect(wrapper.findAll('[data-kind]')).toHaveLength(kinds.length)
    await setLocale('en-US')
    await search().setValue('email address')
    expect(wrapper.findAll('[data-kind]')).toHaveLength(1)
    expect(choice('EMAIL', 'warn').text()).toBe('Warn and send')
    expect(wrapper.text()).toContain('Changes apply after saving.')
    await choice('EMAIL', 'warn').trigger('click')
    expect(confirm).toHaveBeenCalledWith(expect.objectContaining({
      message: expect.stringContaining('upstream unchanged'),
    }))
  })

  it('accepts confirmation after a harmless re-render but rejects a removed category', async () => {
    open()
    for (const available of [[...kinds], kinds.filter(k => k !== 'PASSWORD')]) {
      let approve!: (v: boolean) => void
      confirm.mockReturnValueOnce(new Promise<boolean>(resolve => { approve = resolve }))
      await choice('PASSWORD', 'warn').trigger('click')
      await wrapper.setProps({ kinds: available })
      approve(true)
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual([
        available.includes('PASSWORD') ? { PASSWORD: 'warn' } : {},
      ])
      if (available.includes('PASSWORD')) await choice('PASSWORD', 'mask').trigger('click')
    }
  })
})
