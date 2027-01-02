// Adapted from yetone/magpie e004e9c, plugins/redact/settings.js (MIT).
import type { MagpieRule } from '@/api/magpie'

export type ListName = 'words' | 'allow' | 'rules'
export type PatternType = 'prefix' | 'regex'
export type Entry = string | MagpieRule
export type Issue = 'invalidWord' | 'invalidKind' | 'invalidPrefix' | 'invalidRegex' | 'invalidJson' |
  'invalidControl' | 'tooManyWords' | 'tooManyRules' | 'duplicate'
type Batch = { items: Entry[]; issue?: Issue }
const control = /[\p{Cc}\p{Cs}]/u
const name = /^[A-Z][A-Z0-9_]{0,23}$/
const encoder = new TextEncoder()

export function asRule(kind: string, by: PatternType, value: string): MagpieRule {
  return by === 'prefix' ? { kind, prefix: value } : { kind, regex: value }
}

export function entryText(entry: Entry): string {
  return typeof entry === 'string' ? entry : (entry.prefix ?? entry.regex ?? '')
}

export function serialize(items: Entry[], rules: boolean) {
  if (!rules) return items.join('\n')
  const list = items.map(item => {
    const rule = item as MagpieRule
    return asRule(rule.kind, rule.prefix ? 'prefix' : 'regex', entryText(rule))
  })
  return JSON.stringify(list, null, 2)
}

function validate(entry: Entry): Issue | undefined {
  const text = entryText(entry)
  if (typeof entry === 'string') {
    if (!text || [...text].length > 128) return 'invalidWord'
    return
  }
  if (!name.test(entry.kind) || entry.kind.endsWith('_')) return 'invalidKind'
  // Go checks len(rule.Prefix/Regex) in UTF-8. RE2 syntax and empty-match
  // checks belong to the native engine on trial/save, never JS RegExp.
  const bytes = encoder.encode(text).byteLength
  if (entry.prefix !== undefined) {
    if (bytes < 3 || bytes > 64) return 'invalidPrefix'
  } else if (bytes < 1 || bytes > 300) return 'invalidRegex'
}

function parseJSON(source: string): MagpieRule[] {
  const json = JSON.parse(source)
  const list: unknown = Array.isArray(json) ? json : json?.redactRules ?? json?.rules ?? [json]
  if (!Array.isArray(list)) throw new Error()
  return list.map(item => {
    if (!item || typeof item.kind !== 'string' || Object.keys(item).length !== 2) throw new Error()
    const by = Object.hasOwn(item, 'prefix') ? 'prefix' : 'regex'
    if (typeof item[by] !== 'string' || control.test(item[by]) || control.test(item.kind)) throw new Error()
    return asRule(item.kind.trim(), by, item[by].trim())
  })
}

function lines(text: string, rules: boolean, by: PatternType): Entry[] {
  const source = text.trim()
  // A RE2 character class such as [A-Z] is a pattern, not a JSON array.
  if (rules && /^(?:\{|\[\s*(?:\{|\]|"|null\b|true\b|false\b))/.test(source)) return parseJSON(source)
  const result: Entry[] = []
  for (const raw of text.split(rules ? /[\r\n]/ : /[,，\r\n]/)) {
    if (!raw.trim()) continue
    if (!rules) {
      result.push(raw)
      continue
    }
    const pair = /^([\p{L}_][\p{L}\p{N}_ .-]*)[\t=:,，：](.*)$/u.exec(raw.trim())
    result.push(asRule(pair ? pair[1].trim() : 'CUSTOM', by, pair ? pair[2] : raw))
  }
  return result
}

export function prepare(
  existing: Entry[], rules: boolean, input: Entry | { bulk: string }, by: PatternType, edit: number,
): Batch {
  let candidates: Entry[]
  try {
    candidates = typeof input === 'object' && 'bulk' in input ? lines(input.bulk, rules, by) : [input]
  } catch {
    return { items: [], issue: 'invalidJson' }
  }
  const seen = new Set(existing.filter((_, i) => i !== edit).map(item => serialize([item], rules)))
  const items: Entry[] = []
  for (const item of candidates) {
    const text = entryText(item)
    if (control.test(text) || (typeof item !== 'string' && control.test(item.kind))) return { items: [], issue: 'invalidControl' }
    const clean = typeof item === 'string'
      ? text.trim()
      : asRule(item.kind.trim(), item.prefix !== undefined ? 'prefix' : 'regex', text.trim())
    const issue = validate(clean)
    if (issue) return { items: [], issue }
    const id = serialize([clean], rules)
    if (seen.has(id)) continue
    seen.add(id)
    if (seen.size > (rules ? 32 : 128)) return { items: [], issue: rules ? 'tooManyRules' : 'tooManyWords' }
    items.push(clean)
  }
  return items.length ? { items } : { items: [], issue: 'duplicate' }
}
