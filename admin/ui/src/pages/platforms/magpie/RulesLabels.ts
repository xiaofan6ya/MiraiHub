// Adapted from yetone/magpie e004e9c, plugins/redact/settings.js (MIT).
import { computed } from 'vue'
import { useI18n } from '@/i18n'

const zh = {
  words: '遮盖词表', allow: '从不遮盖', rules: '自定义遮盖规则',
  wordsHint: '可添加名称、代号或主机名。词表优先于「从不遮盖」。引擎跳过单字节词条，整段文本不足 3 个 UTF-8 字节时也会跳过。',
  allowHint: '完整匹配时忽略大小写。命中项可能原样发给星驰，请只添加可公开的内容。',
  allowMore: '含 * 的条目可能放行多项个人信息、网络名称或其他密钥。自定义规则需要完整值才可放行。',
  rulesHint: '为未识别的内容添加前缀或 RE2 表达式。沿用内置类别名时，该类别的处理方式也会生效。',
  words_any_case: '忽略大小写', words_whole: '只匹配完整词', shape: '按原格式替换密钥',
  words_any_caseHint: '例如 ABC 也能匹配 abc。', words_wholeHint: '例如 ABC 不会匹配 XABCD 中的部分内容。',
  shapeHint: '符合条件的密钥会换成保留前缀、长度和分隔符的虚构值。其余内容仍使用占位符。',
  show: '显示', hide: '隐藏', add: '添加', edit: '编辑', apply: '应用', cancel: '取消', remove: '移除',
  copy: '复制原文', export: '复制 JSON', copied: '已复制到剪贴板。', copyFailed: '未能复制，请检查剪贴板权限。',
  import: '批量导入', append: '导入', count: '待添加', bulk: '待导入内容',
  wordPaste: '每行一个词，或使用中英文逗号分隔。已有词条和重复项会跳过。',
  rulePaste: '粘贴规则 JSON，或每行输入「类别=匹配内容」。逐行导入时请选好类型，省略类别时使用 CUSTOM。',
  value: '输入词条', kind: '类别名', method: '匹配方式', prefix: '前缀', regex: 'RE2 正则',
  kindHint: '类别名以大写字母开头，仅含 A–Z、0–9 和下划线，最多 24 位，末尾不能用下划线。',
  prefixHint: '前缀为 3–64 个 UTF-8 字节，后面需紧跟至少 8 个英文字母、数字、下划线或短横线。',
  regexHint: 'RE2 最多 300 个 UTF-8 字节，不可匹配空串。有捕获组时取第一组，目标至少 4 字节。试用或保存时由引擎校验。',
  pending: '尚未加入草稿，请先添加、应用、导入或取消。',
  invalidWord: '每个词条需包含 1–128 个字符。', invalidKind: '请按要求填写类别名。',
  invalidPrefix: '前缀需为 3–64 个 UTF-8 字节。', invalidRegex: 'RE2 规则需为 1–300 个 UTF-8 字节。',
  invalidJson: '请检查 JSON。每条规则需要 kind 和 prefix 或 regex 中的一项。',
  invalidControl: '内容不能包含控制字符或无效字符。',
  tooManyWords: '每个词表最多 128 项。', tooManyRules: '最多可添加 32 条规则。', duplicate: '没有新的条目可以添加。',
}
const en: typeof zh = {
  words: 'Masked words', allow: 'Never mask', rules: 'Masking rules',
  wordsHint: 'Names, codes and hosts here take precedence over Never mask. The engine skips single-byte entries and text shorter than 3 UTF-8 bytes.',
  allowHint: 'Full values match regardless of case. Xingchi may receive these values unmasked. Only add public information.',
  allowMore: 'Patterns with * may allow multiple personal details, network names or generic secrets. Custom rules require a full value.',
  rulesHint: 'Describe a value with a prefix or RE2 expression. Using a built-in category also applies its action.',
  words_any_case: 'Ignore case', words_whole: 'Whole words only', shape: 'Preserve key format',
  words_any_caseHint: 'ABC also matches abc.', words_wholeHint: 'ABC does not match part of XABCD.',
  shapeHint: 'Eligible keys become fictional values with the same prefix, length and separators. Other values use placeholders.',
  show: 'Show', hide: 'Hide', add: 'Add', edit: 'Edit', apply: 'Apply', cancel: 'Cancel', remove: 'Remove',
  copy: 'Copy original text', export: 'Copy JSON', copied: 'Copied to the clipboard.', copyFailed: 'Could not copy. Check clipboard permissions.',
  import: 'Bulk import', append: 'Import', count: 'New entries', bulk: 'Entries to import',
  wordPaste: 'Paste one word per line or separate words with commas. Existing entries and duplicates are skipped.',
  rulePaste: 'Paste JSON or one CATEGORY=pattern per line. Choose the type for plain text. Unnamed rules use CUSTOM.',
  value: 'Enter a word', kind: 'Category name', method: 'Match type', prefix: 'Prefix', regex: 'RE2 regex',
  kindHint: 'Use up to 24 characters from A–Z, 0–9 and _. Start with a letter and do not end with an underscore.',
  prefixHint: 'Use 3–64 UTF-8 bytes followed by at least 8 English letters, digits, underscores or hyphens.',
  regexHint: 'Use up to 300 UTF-8 bytes. Empty matches are invalid. Group 1 takes precedence. Matches must be at least 4 bytes. The engine checks RE2 on trial or save.',
  pending: 'These edits are pending. Add, apply, import or cancel them first.',
  invalidWord: 'Use 1–128 characters per entry.', invalidKind: 'Check the category name.',
  invalidPrefix: 'Prefixes must be 3–64 UTF-8 bytes.', invalidRegex: 'RE2 expressions must be 1–300 UTF-8 bytes.',
  invalidJson: 'Check the JSON. Each rule needs kind and exactly one of prefix or regex.',
  invalidControl: 'Control characters and invalid characters are not allowed.',
  tooManyWords: 'Each list holds up to 128 entries.', tooManyRules: 'Add up to 32 rules.', duplicate: 'No new entries to add.',
}
export function useRuleLabels() {
  const { locale } = useI18n()
  return computed(() => locale.value === 'zh-CN' ? zh : en)
}
