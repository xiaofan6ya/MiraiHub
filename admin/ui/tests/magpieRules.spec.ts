import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { ref } from 'vue'
import type { MagpieOptions } from '@/api/magpie'
import { setLocale } from '@/i18n'
import { copyText } from '@/composables/useCopy'
import Rules from '@/pages/platforms/magpie/Rules.vue'

vi.mock('@/composables/useCopy', () => ({ copyText: vi.fn() }))
let wrapper: VueWrapper
const value = ref<MagpieOptions>()
function open(overrides?: Partial<MagpieOptions>) {
  const source: MagpieOptions = {
    words: ['sample-word'], allow: ['sample-exception'], words_any_case: false, words_whole: false,
    shape: false, rules: [{ kind: 'DEMO_TYPE', prefix: 'demo-pattern' }], ...overrides,
  }
  value.value = source
  wrapper = mount(Rules, {
    props: {
      modelValue: source,
      'onUpdate:modelValue': (next: MagpieOptions) => {
        value.value = next
        void wrapper.setProps({ modelValue: next })
      },
    },
  })
  return source
}
const box = (field: string) => wrapper.get('[data-list="' + field + '"]')
function button(section: ReturnType<typeof box>, label: string) {
  const node = section.findAll('button').find(b => b.text() === label)
  if (!node) throw new Error('Missing ' + label)
  return node
}
async function paste(section: ReturnType<typeof box>, text: string) {
  await button(section, '批量导入').trigger('click')
  await section.get('textarea').trigger('paste', { clipboardData: { getData: () => text } })
}
beforeEach(async () => {
  await setLocale('zh-CN')
  vi.mocked(copyText).mockReset().mockResolvedValue(true)
})
afterEach(async () => {
  wrapper.unmount()
  vi.restoreAllMocks()
  await setLocale('zh-CN')
})

describe('Magpie custom rules', () => {
  it('keeps originals out of list markup until explicitly shown, does not persist drafts', async () => {
    const writes = vi.spyOn(Storage.prototype, 'setItem')
    open()
    for (const secret of ['sample-word', 'sample-exception', 'DEMO_TYPE', 'demo-pattern']) {
      expect(wrapper.html()).not.toContain(secret)
    }
    for (const input of wrapper.findAll('input:not([type=checkbox])')) {
      expect(input.attributes('autocomplete')).toBe('off')
      expect(input.attributes('spellcheck')).toBe('false')
    }
    await button(box('words'), '显示').trigger('click')
    expect(box('words').text()).toContain('sample-word')
    expect(wrapper.html()).not.toContain('sample-exception')
    await button(box('words'), '隐藏').trigger('click')
    expect(wrapper.html()).not.toContain('sample-word')
    expect(copyText).not.toHaveBeenCalled()
    expect(writes).not.toHaveBeenCalled()
  })

  it('imports deduplicated words as a single draft update and copies only on request', async () => {
    const source = open()
    const words = box('words')
    await paste(words, ' sample-word\r\nnew one，another,new one\n')
    expect(words.get('textarea').attributes('autocomplete')).toBe('off')
    expect(words.text()).not.toContain('another')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    await button(words, '导入').trigger('click')
    expect(source.words).toEqual(['sample-word'])
    expect(value.value?.words).toEqual(['sample-word', 'new one', 'another'])
    expect(wrapper.emitted('update:modelValue')).toHaveLength(1)
    expect(copyText).not.toHaveBeenCalled()
    await button(words, '复制原文').trigger('click')
    await flushPromises()
    expect(copyText).toHaveBeenCalledWith('sample-word\nnew one\nanother')
    expect(words.text()).toContain('已复制')
  })

  it('edits the exception list separately and changes each flag without mutating the input', async () => {
    const source = open()
    const allow = box('allow')
    await button(allow, '编辑').trigger('click')
    await allow.get('input').setValue('new exception')
    await button(allow, '应用').trigger('click')
    expect(value.value?.allow).toEqual(['new exception'])
    expect(source.allow).toEqual(['sample-exception'])
    await button(allow, '移除').trigger('click')
    expect(value.value?.allow).toEqual([])
    for (const flag of ['words_any_case', 'words_whole', 'shape'] as const) {
      await wrapper.get('[data-flag="' + flag + '"]').setValue(true)
      expect(value.value?.[flag]).toBe(true)
      expect(source[flag]).toBe(false)
    }
    expect(value.value?.words).toEqual(source.words)
  })

  it('counts Unicode characters, rejects controls and oversized lists with no partial import', async () => {
    open({ words: [] })
    const words = box('words')
    await words.get('input').setValue('😀'.repeat(128))
    await button(words, '添加').trigger('click')
    expect(value.value?.words).toHaveLength(1)
    for (const bad of ['😀'.repeat(129), 'word\tname', Array.from({ length: 128 }, (_, i) => 'n' + i).join('\n')]) {
      await paste(words, 'another\n' + bad)
      expect(words.find('[role="alert"]').exists()).toBe(true)
      expect(button(words, '导入').attributes('disabled')).toBeDefined()
      await button(words, '取消').trigger('click')
    }
    expect(wrapper.emitted('update:modelValue')).toHaveLength(1)
  })

  it('supports prefix edits and RE2 without executing arbitrary patterns in JS', async () => {
    open()
    const rules = box('rules')
    await button(rules, '编辑').trigger('click')
    await rules.get('input[data-kind]').setValue('NEW_LABEL')
    await rules.get('input[data-pattern]').setValue('汉')
    await button(rules, '应用').trigger('click')
    expect(value.value?.rules).toEqual([{ kind: 'NEW_LABEL', prefix: '汉' }])
    await rules.get('select').setValue('regex')
    await rules.get('input[data-kind]').setValue('CUSTOM')
    await rules.get('input[data-pattern]').setValue('(?i)demo-([a-z]+)')
    await button(rules, '添加').trigger('click')
    expect(value.value?.rules[1]).toEqual({ kind: 'CUSTOM', regex: '(?i)demo-([a-z]+)' })
    await button(rules, '复制 JSON').trigger('click')
    expect(JSON.parse(vi.mocked(copyText).mock.calls[0][0])).toEqual(value.value?.rules)
  })

  it('imports JSON and named patterns, skips duplicates and rejects malformed batches atomically', async () => {
    open({ rules: [] })
    const rules = box('rules')
    await rules.get('select').setValue('prefix')
    await paste(rules, 'TEST=demo-\nLABEL\tword-\nTEST=demo-')
    await button(rules, '导入').trigger('click')
    expect(value.value?.rules).toEqual([{ kind: 'TEST', prefix: 'demo-' }, { kind: 'LABEL', prefix: 'word-' }])
    const extra = { kind: 'THIRD', regex: 'item[0-9]{5}' }
    await paste(rules, JSON.stringify({ rules: [extra, ...value.value!.rules] }))
    await button(rules, '导入').trigger('click')
    expect(value.value?.rules).toHaveLength(3)
    for (const bad of [
      '[{"kind":"DEMO",', JSON.stringify([extra, { ...extra, prefix: 'both' }]),
      JSON.stringify({ kind: 'ROLE_', prefix: 'bad' }), JSON.stringify({ kind: 'A'.repeat(25), prefix: 'bad' }),
      JSON.stringify({ kind: 'ROLE', regex: '汉'.repeat(101) }), 'TEST=ab', 'TEST=' + '汉'.repeat(22),
      JSON.stringify(Array.from({ length: 33 }, (_, i) => ({ kind: 'NEW', prefix: 'code_' + i }))),
    ]) {
      await paste(rules, bad)
      expect(rules.find('[role="alert"]').exists()).toBe(true)
      expect(button(rules, '导入').attributes('disabled')).toBeDefined()
      await button(rules, '取消').trigger('click')
    }
    expect(wrapper.emitted('update:modelValue')).toHaveLength(2)
  })

  it('keeps the parent informed until all pending edits are applied or cancelled', async () => {
    open()
    const words = box('words')
    const allow = box('allow')
    await words.get('input').setValue('new entry')
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([true])
    await allow.get('input').setValue('second entry')
    await button(words, '添加').trigger('click')
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([true])
    await allow.get('input').trigger('keydown', { key: 'Escape' })
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([false])
    expect(value.value?.allow).toEqual(['sample-exception'])
    await paste(box('rules'), 'EXAMPLE=demo')
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([true])
    await button(box('rules'), '取消').trigger('click')
    expect(wrapper.emitted('editing')?.at(-1)).toEqual([false])
  })

  it('accepts a multiline paste into the new-word input and keeps hidden imports masked', async () => {
    open({ words: [] })
    const words = box('words')
    await words.get('input').trigger('paste', { clipboardData: { getData: () => 'one\r\ntwo' } })
    const area = words.get('textarea')
    expect(area.element.value).not.toContain('two')
    await button(words, '显示').trigger('click')
    expect(area.element.value).toBe('one\ntwo')
    await button(words, '隐藏').trigger('click')
    expect(area.element.value).not.toContain('two')
    await area.trigger('keydown', { key: 'Enter', ctrlKey: true })
    expect(value.value?.words).toEqual(['one', 'two'])
  })

  it('retains surrounding text on paste and leaves prior values intact when copying fails', async () => {
    open({ words: [] })
    const words = box('words')
    const input = words.get('input')
    await input.setValue('onefour')
    input.element.setSelectionRange(3, 3)
    await input.trigger('paste', { clipboardData: { getData: () => '\ntwo,three\n' } })
    await button(words, '导入').trigger('click')
    expect(value.value?.words).toEqual(['one', 'two', 'three', 'four'])
    vi.mocked(copyText).mockResolvedValueOnce(false)
    await button(words, '复制原文').trigger('click')
    await flushPromises()
    expect(words.text()).toContain('未能复制')
    expect(words.text()).not.toContain('three')
    expect(wrapper.emitted('update:modelValue')).toHaveLength(1)
  })

  it('previews only on reveal and imports a bare RE2 character class as CUSTOM', async () => {
    open({ rules: [] })
    const rules = box('rules')
    await rules.get('select').setValue('regex')
    await paste(rules, '[A-Z]{5}\\d+\nABC=demo[0-9]{4}')
    expect(rules.text()).not.toContain('demo[0-9]')
    await button(rules, '显示').trigger('click')
    expect(rules.findAll('.mp-preview li')).toHaveLength(2)
    expect(rules.get('.mp-preview').text()).toContain('CUSTOM')
    await button(rules, '隐藏').trigger('click')
    expect(rules.find('.mp-preview').exists()).toBe(false)
    await button(rules, '导入').trigger('click')
    expect(value.value?.rules).toEqual([
      { kind: 'CUSTOM', regex: '[A-Z]{5}\\d+' },
      { kind: 'ABC', regex: 'demo[0-9]{4}' },
    ])
  })

  it('disables changes and hides shown values when saving, and responds to locale changes', async () => {
    open()
    await button(box('rules'), '显示').trigger('click')
    expect(wrapper.text()).toContain('DEMO_TYPE')
    await wrapper.setProps({ disabled: true })
    expect(wrapper.text()).not.toContain('DEMO_TYPE')
    for (const control of wrapper.findAll('button, input, select')) {
      expect(control.element.matches(':disabled')).toBe(true)
    }
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    await setLocale('en-US')
    expect(wrapper.text()).toContain('Never mask')
    expect(wrapper.text()).toContain('Whole words only')
    expect(wrapper.text()).toContain('Masking rules')
  })
})
