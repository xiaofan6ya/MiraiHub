// Adapted from yetone/magpie e004e9c, internal/masking/set.go and internal/redact/more.go (MIT).
import type { MagpieOptions, MagpiePolicy, MagpieRule } from '@/api/magpie'
import { prepare } from './RulesData'

const localKind = 'miraihub-xingchi-masking'
const upstreamKind = 'magpie-masking'
export const maxTransferBytes = 256 * 1024
const encoder = new TextEncoder()
type Fields = Record<string, unknown>
type Issue = 'invalid' | 'tooLarge' | 'duplicate' | 'profile' | 'model' | 'images' | 'actions' | 'entries'

export class TransferError extends Error {
  constructor(readonly code: Issue) { super(code) }
}

function ensure(value: unknown, issue: Issue = 'invalid'): asserts value {
  if (!value) throw new TransferError(issue)
}

function fields(value: unknown, keys?: string[]): Fields {
  ensure(value && typeof value === 'object' && !Array.isArray(value))
  if (keys) ensure(Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k)))
  return value as Fields
}

function parse(text: string): Fields {
  ensure(text.length <= maxTransferBytes && encoder.encode(text).length <= maxTransferBytes, 'tooLarge')
  let data: unknown
  try { data = JSON.parse(text) } catch { throw new TransferError('invalid') }
  // JSON.parse accepts duplicate names, including different escape spellings.
  // Tokenize the already validated JSON, consuming complete string values so
  // braces and colons in user terms or RE2 patterns never affect the scopes.
  const scopes: Set<string>[] = []
  for (const match of text.matchAll(/"(?:[^"\\]|\\.)*"(\s*:)?|[{}]/g)) {
    if (match[0] === '{') {
      ensure(scopes.length < 8)
      scopes.push(new Set())
    } else if (match[0] === '}') {
      scopes.pop()
    } else if (match[1]) {
      const name: string = JSON.parse(match[0].slice(0, -match[1].length))
      const current = scopes[scopes.length - 1]
      ensure(!current.has(name), 'duplicate')
      current.add(name)
    }
  }
  return fields(data)
}

function list(input: unknown): string[] {
  ensure(Array.isArray(input) && input.length <= 128, 'entries')
  const result: string[] = []
  for (const item of input) {
    ensure(typeof item === 'string' && !!item && item === item.trim(), 'entries')
    ensure(!prepare([], false, item, 'prefix', -1).issue, 'entries')
    result.push(item)
  }
  ensure(new Set(result).size === result.length, 'duplicate')
  return result
}

function rules(input: unknown): MagpieRule[] {
  ensure(Array.isArray(input) && input.length <= 32, 'entries')
  const seen = new Set<string>()
  return input.map(raw => {
    const item = fields(raw)
    const type = Object.hasOwn(item, 'prefix') ? 'prefix' : 'regex'
    fields(raw, ['kind', type])
    const pattern = item[type]
    ensure(typeof item.kind === 'string' && item.kind === item.kind.trim() &&
      typeof pattern === 'string' && pattern === pattern.trim(), 'entries')
    const rule = { kind: item.kind, [type]: pattern }
    ensure(!prepare([], true, rule, type, -1).issue, 'entries')
    const key = JSON.stringify(rule)
    ensure(!seen.has(key), 'duplicate')
    seen.add(key)
    return rule
  })
}

function options(input: unknown): MagpieOptions {
  const data = fields(input, ['shape', 'words_any_case', 'words_whole', 'words', 'allow', 'rules'])
  const { shape, words_any_case, words_whole } = data
  ensure(typeof shape === 'boolean' && typeof words_any_case === 'boolean' && typeof words_whole === 'boolean')
  return { shape, words_any_case, words_whole, words: list(data.words), allow: list(data.allow), rules: rules(data.rules) }
}

function validate(data: Fields, kinds: string[]): MagpiePolicy {
  const { mode } = data
  ensure(mode === 'off' || mode === 'normal' || mode === 'strict', 'profile')
  const actions: MagpiePolicy['actions'] = {}
  for (const [id, value] of Object.entries(fields(data.actions))) {
    ensure(/^[A-Z][A-Z0-9_]*$/.test(id) && kinds.includes(id) && (value === 'warn' || value === 'block'), 'actions')
    actions[id] = value
  }
  return { mode, actions, options: options(data.options) }
}

// Category IDs differ from action kinds. "home" and "userhost" are
// independent and both must be enabled for strict mode.
const defaults = ['ssn', 'passport', 'iban', 'birthday', 'mac', 'serial']
const extra = ['uscc', 'home', 'userhost', 'ip', 'bucket']
function profile(data: Fields): MagpiePolicy['mode'] {
  ensure(data.redact === true && (!Object.hasOwn(data, 'off') || data.off === false) &&
    typeof data.personal === 'boolean', 'profile')
  const cats = fields(data.kinds)
  for (const [id, on] of Object.entries(cats)) {
    ensure(typeof on === 'boolean' && (defaults.includes(id) || extra.includes(id)), 'profile')
  }
  ensure(defaults.every(id => cats[id] !== false), 'profile')
  if (extra.every(id => cats[id] !== true)) return data.personal ? 'normal' : 'off'
  ensure(data.personal && extra.every(id => cats[id] === true), 'profile')
  return 'strict'
}

function convert(data: Fields): Fields {
  // An older upstream Set without "images" enables image masking on import.
  ensure(Object.hasOwn(data, 'images'), 'images')
  const required = ['kind', 'version', 'redact', 'shape', 'personal', 'kinds', 'words', 'anyCase',
    'whole', 'rules', 'actions', 'allow', 'model', 'images']
  if (Object.hasOwn(data, 'off')) required.push('off')
  fields(data, required)
  const model = fields(data.model, ['on', 'name', 'scores'])
  ensure(model.on === false && model.name === '' && !Object.keys(fields(model.scores)).length, 'model')
  const images = fields(data.images, ['on', 'strict'])
  ensure(images.on === false && images.strict === false, 'images')
  return {
    mode: profile(data), actions: data.actions,
    options: {
      words: data.words, rules: data.rules, allow: data.allow,
      shape: data.shape, words_any_case: data.anyCase, words_whole: data.whole,
    },
  }
}

export function importPolicy(text: string, kinds: string[]): MagpiePolicy {
  const data = parse(text)
  ensure(data.version === 1)
  if (data.kind === upstreamKind) return validate(convert(data), kinds)
  ensure(data.kind === localKind)
  return validate(fields(data, ['kind', 'version', 'mode', 'actions', 'options']), kinds)
}

export function validatedPolicy({ mode, actions, options }: MagpiePolicy, kinds: string[]): MagpiePolicy {
  return validate({ mode, actions, options }, kinds)
}

export function exportPolicy({ mode, actions, options }: MagpiePolicy, kinds: string[]): string {
  // The caller may pass a full MagpieSettings. Never spread that object.
  const policy = validatedPolicy({ mode, actions, options }, kinds)
  return JSON.stringify({ kind: localKind, version: 1, ...policy }, null, 2)
}
