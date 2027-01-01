<script setup lang="ts">
/**
 * 使用条款确认闸（SPA 内）。
 *
 * 服务端 /admin 不再直接下发无脚本的条款表单页：桌面 / 安卓壳依赖页面脚本
 * 初始化（WBMobile.initialize / 桌面桥接），服务端换成纯表单页时启动页永远
 * 等不到 ready。改为 SPA 挂载后先查 /api/terms/status，未同意时在路由视图
 * 之上渲染本组件，确认后 POST /api/terms/accept 再放行。
 *
 * 注意：本机壳的会话 Cookie 由壳在页面加载后异步换取（WBMobile.initialize /
 * ensureDesktopSession）。状态查询因此用裸 fetch + 重试，不能走全局 http()：
 * 后者遇到 401 会触发统一跳转，壳还没换到 Cookie 时就会把页面刷掉。
 */
import { onMounted, ref } from 'vue'
import { http, ApiError } from '@/api/http'
import { ensureDesktopSession } from '@/platform/desktop'

const checking = ref(true)
const accepted = ref(false)
const accepting = ref(false)
const errorText = ref('')
const title = ref('MiraiHub 使用条款与免责声明')
const version = ref('')
const label = ref('我已阅读并同意全部条款')
const clauses = ref<string[]>([])
const agree = ref(false)

interface TermsStatus {
  accepted?: boolean
  title?: string
  version?: string
  label?: string
  clauses?: string[]
}

const STATUS_POLL_MS = 500
const STATUS_RETRIES = 30

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/** 查条款状态；401 多半是壳的会话还没换好，退避重试，不触发全局跳转。 */
async function fetchStatus(): Promise<{ ok: boolean; payload: TermsStatus }> {
  for (let attempt = 0; attempt < STATUS_RETRIES; attempt += 1) {
    try {
      const response = await fetch('/api/terms/status', {
        credentials: 'same-origin',
        cache: 'no-store',
        headers: { Accept: 'application/json' },
      })
      if (response.status === 401) {
        await sleep(STATUS_POLL_MS)
        continue
      }
      if (!response.ok) return { ok: false, payload: {} }
      return { ok: true, payload: (await response.json()) as TermsStatus }
    } catch {
      await sleep(STATUS_POLL_MS)
    }
  }
  return { ok: false, payload: {} }
}

async function accept(): Promise<void> {
  if (accepting.value) return
  errorText.value = ''
  if (!agree.value) {
    errorText.value = '请先勾选同意条款后再继续'
    return
  }
  accepting.value = true
  try {
    await http('POST', '/api/terms/accept', { body: { version: version.value } })
    accepted.value = true
  } catch (error) {
    errorText.value = error instanceof ApiError ? error.message : '条款确认失败，请重试'
  } finally {
    accepting.value = false
  }
}

onMounted(async () => {
  try {
    // 桌面壳的 local_shell 换 Cookie 原本在 AppShell.onMounted 里做，而 AppShell
    // 现在要等条款确认后才挂载 —— 这里先握手一次，避免永远 401。
    // 非桌面壳立即返回 false，不产生请求。
    await ensureDesktopSession().catch(() => false)
    const { ok, payload } = await fetchStatus()
    // 接口不可用（旧后端）或会话确实失效：放行，由 AppShell / http 层处理登录。
    accepted.value = !ok || payload?.accepted !== false
    if (payload?.title) title.value = String(payload.title)
    if (payload?.version) version.value = String(payload.version)
    if (payload?.label) label.value = String(payload.label)
    clauses.value = Array.isArray(payload?.clauses) ? payload.clauses.map(String) : []
  } catch {
    accepted.value = true
  } finally {
    checking.value = false
  }
})
</script>

<template>
  <div v-if="checking" class="terms-check" role="status">正在检查使用条款…</div>
  <div v-else-if="!accepted" class="terms-gate" role="dialog" aria-modal="true" :aria-label="title">
    <div class="terms-gate__card">
      <h1>{{ title }}</h1>
      <p v-if="version" class="terms-gate__meta">版本 v{{ version }}</p>
      <ul v-if="clauses.length" class="terms-gate__clauses">
        <li v-for="(clause, i) in clauses" :key="i">{{ clause }}</li>
      </ul>
      <label class="terms-gate__check">
        <input v-model="agree" type="checkbox" />
        <span>{{ label }}</span>
      </label>
      <p v-if="errorText" class="terms-gate__error" role="alert">{{ errorText }}</p>
      <button type="button" class="terms-gate__submit" :disabled="accepting" @click="accept">
        {{ accepting ? '正在确认…' : '同意并进入' }}
      </button>
    </div>
  </div>
  <slot v-else />
</template>

<style scoped>
.terms-check{padding:40px 20px;text-align:center;color:var(--fg-muted)}
.terms-gate{display:flex;align-items:center;justify-content:center;min-height:100vh;padding:24px;background:var(--bg)}
.terms-gate__card{width:100%;max-width:640px;background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:28px;box-shadow:var(--shadow-2)}
.terms-gate__card h1{margin:0 0 6px;font-size:20px;color:var(--fg)}
.terms-gate__meta{margin:0 0 16px;font-size:12px;color:var(--fg-muted)}
.terms-gate__clauses{margin:0 0 18px;padding-left:20px;color:var(--fg-2);font-size:13px;line-height:1.8}
.terms-gate__check{display:flex;gap:10px;align-items:flex-start;font-size:13px;color:var(--fg);cursor:pointer;margin-bottom:16px}
.terms-gate__check input{margin-top:3px}
.terms-gate__error{margin:0 0 12px;padding:10px 12px;border-radius:8px;background:var(--danger-soft);color:var(--danger);font-size:12px}
.terms-gate__submit{width:100%;min-height:44px;border:0;border-radius:10px;background:var(--brand);color:var(--brand-fg);font:inherit;font-weight:500;cursor:pointer}
.terms-gate__submit:disabled{opacity:.65;cursor:wait}
</style>
