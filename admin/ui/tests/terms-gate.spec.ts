import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { mount } from '@vue/test-utils'
import TermsGate from '@/components/TermsGate.vue'
import { ApiError } from '@/api/http'

const httpMock = vi.fn()
vi.mock('@/api/http', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/http')>()
  return { ...actual, http: (...args: unknown[]) => httpMock(...args) }
})

const flush = () => new Promise((resolve) => setTimeout(resolve, 0))
const originalFetch = globalThis.fetch

function mockStatus(status: number, body: unknown): void {
  globalThis.fetch = vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  }) as unknown as typeof fetch
}

describe('TermsGate', () => {
  beforeEach(() => {
    httpMock.mockReset()
  })

  afterEach(() => {
    globalThis.fetch = originalFetch
  })

  it('已接受时直接放行槽位内容', async () => {
    mockStatus(200, { accepted: true })
    const wrapper = mount(TermsGate, { slots: { default: '<div class="content">OK</div>' } })
    await flush()
    await flush()
    expect(wrapper.find('.content').exists()).toBe(true)
    expect(wrapper.find('.terms-gate').exists()).toBe(false)
  })

  it('未接受时显示条款并允许确认', async () => {
    mockStatus(200, { accepted: false, title: '条款', version: '1.0', label: '同意', clauses: ['条款一'] })
    httpMock.mockResolvedValue({ ok: true })
    const wrapper = mount(TermsGate, { slots: { default: '<div class="content">OK</div>' } })
    await flush()
    await flush()
    expect(wrapper.find('.terms-gate').exists()).toBe(true)
    expect(wrapper.find('.content').exists()).toBe(false)
    await wrapper.find('input[type=checkbox]').setValue(true)
    await wrapper.find('button').trigger('click')
    await flush()
    expect(httpMock).toHaveBeenCalledWith('POST', '/api/terms/accept', { body: { version: '1.0' } })
    expect(wrapper.find('.content').exists()).toBe(true)
  })

  it('旧后端没有条款接口时放行', async () => {
    mockStatus(404, {})
    const wrapper = mount(TermsGate, { slots: { default: '<div class="content">OK</div>' } })
    await flush()
    await flush()
    expect(wrapper.find('.content').exists()).toBe(true)
  })

  it('会话还没换好时的 401 会重试而不是直接跳转', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: false, status: 401, json: () => Promise.resolve({}) })
      .mockResolvedValueOnce({ ok: true, status: 200, json: () => Promise.resolve({ accepted: true }) })
    globalThis.fetch = fetchMock as unknown as typeof fetch
    const wrapper = mount(TermsGate, { slots: { default: '<div class="content">OK</div>' } })
    await new Promise((resolve) => setTimeout(resolve, 700))
    await flush()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(wrapper.find('.content').exists()).toBe(true)
  })
})
