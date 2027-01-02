/** Xingchi's Magpie integration. No text or settings in query strings or browser storage. */
import { http } from './http'
import type { PrivacyActions, PrivacyMode } from './plugins'

export interface MagpieHit {
  kind: string
  by: 'rule' | 'known' | 'word' | 'yours'
  action: 'mask' | 'warn' | 'block'
  count: number
}
export interface MagpieRecord {
  id: number
  at: number
  mode: PrivacyMode
  result: 'finished' | 'blocked' | 'closed'
  restored: number
  unresolved: number
  hits: MagpieHit[]
}
export interface MagpieHistory {
  days: 7 | 30
  series: { day: string; masked: number; requests: number }[]
  requests: number
  masked: number
  warned: number
  blocked: number
  restored: number
  unresolved: number
  groups: MagpieHit[]
  records: MagpieRecord[]
  more: boolean
}
export interface MagpieRule {
  kind: string
  prefix?: string
  regex?: string
}
export interface MagpieOptions {
  words: string[]
  allow: string[]
  words_any_case: boolean
  words_whole: boolean
  shape: boolean
  rules: MagpieRule[]
}
export interface MagpiePolicy {
  mode: PrivacyMode
  actions: PrivacyActions
  options: MagpieOptions
}
export interface MagpieSettings extends MagpiePolicy {
  revision: string
  enabled: boolean
  master: boolean
  kinds: string[]
}
export interface MagpieTrial {
  after: string
  hits: MagpieHit[]
  blocked: boolean
  restored: number
  unresolved: number
  roundtrip: boolean
}

const path = '/api/plugins/xingchi_privacy/magpie'

export function getMagpieHistory(
  query: { days: 7 | 30; kind?: string; action?: string; before?: number },
  signal?: AbortSignal,
) {
  return http<MagpieHistory>('GET', path + '/history', { query, signal })
}

export function getMagpieSettings(signal?: AbortSignal) {
  return http<MagpieSettings>('GET', path + '/settings', { signal })
}

export function saveMagpieSettings({ revision, enabled, mode, actions, options }: MagpieSettings) {
  return http<MagpieSettings>('PUT', path + '/settings', {
    body: { revision, enabled, mode, actions, options },
  })
}

export function tryMagpie({ mode, actions, options }: MagpiePolicy, text: string, signal?: AbortSignal) {
  return http<MagpieTrial>('POST', path + '/try', { body: { mode, actions, options, text }, signal })
}
