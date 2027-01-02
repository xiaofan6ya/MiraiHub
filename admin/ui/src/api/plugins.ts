/**
 * 插件管理（装 / 卸 / 启 / 停 / 打包）的数据层。
 *
 * 后端：admin/routers/plugins.py
 *   GET    /api/plugins                列表（内建 + 已安装）
 *   POST   /api/plugins/install        上传 zip 安装（multipart）
 *   POST   /api/plugins/{id}/enable    启用
 *   POST   /api/plugins/{id}/disable   停用
 *   DELETE /api/plugins/{id}           卸载（?force=1 允许带账号卸载）
 *   GET    /api/plugins/{id}/pack      打包成 zip 下载
 *
 * 平台包的启停需要重启。出站隐私模块即时生效，保留各平台选择。
 */
import { http } from './http'

export type PrivacyMode = 'normal' | 'strict' | 'off'
export type PrivacyActions = Record<string, 'warn' | 'block'>
export interface PrivacyTarget {
  platform: string
  label: string
  enabled: boolean
  mode: PrivacyMode
  engine?: 'magpie'
  panel?: boolean
  kinds?: string[]
  actions?: PrivacyActions
}
export interface PrivacyState {
  enabled: boolean
  available?: boolean
  platforms: PrivacyTarget[]
}
export interface PrivacySample {
  platform: string
  mode: PrivacyMode | 'debug'
  before: string
  after: string
  credential_blocked: boolean
  engine?: 'magpie'
  credential_action?: 'mask' | 'warn' | 'block' | 'off'
  sample_blocked?: boolean
  tool_restored?: boolean
}
const privacyPath = '/api/plugins/xingchi_privacy/settings'

export function previewPrivacy(platform: string, signal: AbortSignal): Promise<PrivacySample> {
  return http<PrivacySample>('GET', '/api/plugins/xingchi_privacy/preview/' + encodeURIComponent(platform), { signal })
}

export function getPrivacy(signal?: AbortSignal): Promise<PrivacyState> {
  return http<PrivacyState>('GET', privacyPath, { signal })
}

export function savePrivacy(
  platform: string, enabled: boolean, mode: PrivacyMode, actions?: PrivacyActions,
): Promise<PrivacyTarget> {
  // Leaving actions out preserves the saved policy. An empty map resets every category to masking.
  const body = actions === undefined ? { enabled, mode } : { enabled, mode, actions }
  return http<PrivacyTarget>('PUT', privacyPath + '/' + encodeURIComponent(platform), { body })
}

export interface PluginItem {
  id: string
  name: string
  version: string
  /** builtin（随仓库发布，可停不可卸）| zip（用户安装，可卸） */
  source: 'builtin' | 'zip' | string
  enabled: boolean
  installed: boolean
  uninstallable: boolean
  /** 装了同名插件覆盖内建实现（改完内建源码 → 打包 → 导入即更新）。 */
  overrides_builtin?: boolean
  /** 本次进程是否真的装配了它（被停用的插件连 import 都不会发生） */
  loaded: boolean
  error: string
  path: string
  installed_at: string | null
  checksum: string
  manifest: Record<string, unknown>
}

export interface PluginMutation {
  plugin?: Record<string, unknown>
  id?: string
  /** 卸载和隐私模块启停即时生效。其他平台的安装或启停需要重启。 */
  restart_required: boolean
  removed_accounts_warning?: number
  /** 卸载时清掉的运行时数据条数。 */
  removed?: { model_configs?: number; schedules?: number }
  /** 热卸载的结果：摘掉的 spec、撤掉的路由。 */
  runtime?: { specs?: string[]; routes?: number; caches_cleared?: boolean }
  note?: string
}

export function listPlugins(signal?: AbortSignal): Promise<{ items: PluginItem[] }> {
  return http<{ items: PluginItem[] }>('GET', '/api/plugins', signal ? { signal } : {})
}

/**
 * 上传 zip 安装。
 * `override` 允许覆盖同名的内建平台 —— 改了内建源码后打包再导入，就是靠它生效。
 */
export function installPlugin(file: File, replace = false, override = false): Promise<PluginMutation> {
  const body = new FormData()
  body.append('file', file)
  const params = new URLSearchParams()
  if (replace) params.set('replace', 'true')
  if (override) params.set('override', 'true')
  const query = params.toString() ? '?' + params.toString() : ''
  return http<PluginMutation>('POST', '/api/plugins/install' + query, { body })
}

export function enablePlugin(id: string): Promise<PluginMutation> {
  return http<PluginMutation>('POST', '/api/plugins/' + encodeURIComponent(id) + '/enable')
}

export function disablePlugin(id: string): Promise<PluginMutation> {
  return http<PluginMutation>('POST', '/api/plugins/' + encodeURIComponent(id) + '/disable')
}

export function uninstallPlugin(id: string, force = false): Promise<PluginMutation> {
  const query = force ? '?force=true' : ''
  return http<PluginMutation>('DELETE', '/api/plugins/' + encodeURIComponent(id) + query)
}

/** 打包下载地址（直接给 <a download> 用，走同源 Cookie 鉴权）。 */
export function packUrl(id: string): string {
  return '/api/plugins/' + encodeURIComponent(id) + '/pack'
}
