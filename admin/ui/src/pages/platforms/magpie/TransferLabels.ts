// Adapted from yetone/magpie e004e9c, plugins/redact/settings.js (MIT).
import { computed } from 'vue'
import { useI18n } from '@/i18n'

const zh = {
  title: '导入与导出脱敏配置', load: '导入配置', export: '导出配置', cancel: '取消',
  scope: '仅交换星驰的保护档位、类别处理方式、词表和规则。平台开关、账号和命中记录保持不变。',
  format: '支持 MiraiHub 星驰 v1，以及关闭模型和图片处理、分类与本地档位一致的 Magpie v1 文本配置。',
  paste: '在这里粘贴 JSON，重新粘贴可替换当前输入。', file: '选择 JSON 文件', reading: '正在读取…',
  replace: '替换草稿', explain: '导入将替换当前草稿，保存后才会生效。RE2 语法和空匹配由引擎在试用或保存时校验。',
  confirm: '我确认导入这些设置，部分原文可能直接发送给星驰。', weaker: '导入后的保护档位将低于当前草稿。',
  words: '遮盖词条', rules: '自定义规则', allow: '从不遮盖', warn: '警告放行', block: '拦截类别',
  caution: '导出的 MiraiHub 星驰 v1 JSON 含明文词表、例外和规则。请妥善保管文件并注意剪贴板同步。',
  download: '下载明文 JSON', copy: '复制明文 JSON', copied: '已复制到剪贴板。', downloaded: '已请求下载。',
  loaded: '已替换脱敏草稿，尚未保存。', readFailed: '无法读取文件，请选择 UTF-8 编码的 JSON。',
  copyFailed: '复制失败，请检查剪贴板权限。', downloadFailed: '无法下载文件，请检查浏览器设置。',
  invalid: '格式、字段或版本不受支持。请使用完整的 v1 脱敏配置。',
  tooLarge: 'JSON 文件或粘贴内容不能超过 256 KiB。', duplicate: '检测到重复字段、词条或规则，无法导入。',
  profile: '请开启密钥遮盖，并使用与基础保护、普通或严格一致的分类组合。',
  model: '不支持本地模型。必须关闭模型，清空模型名称和评分设置。',
  images: '请在原配置中明确关闭图片遮盖和图片严格模式。缺少图片设置的旧版文件无法导入。',
  actions: '配置包含当前星驰不支持的类别或处理方式。', entries: '词表或规则格式不正确，或超出引擎限制。',
}
const en: typeof zh = {
  title: 'Import and export masking settings', load: 'Import settings', export: 'Export settings', cancel: 'Cancel',
  scope: 'Exchange only the Xingchi protection level, category actions, lists and rules. Switches, accounts and history stay unchanged.',
  format: 'Accepts MiraiHub Xingchi v1 and Magpie v1 text profiles with models and images off and matching category settings.',
  paste: 'Paste JSON here. Paste again to replace your input.', file: 'Choose JSON file', reading: 'Reading…',
  replace: 'Replace draft', explain: 'Import replaces the draft. Save to apply it. The engine checks RE2 syntax and empty matches on trial or save.',
  confirm: 'I approve these settings. Original values may be sent to Xingchi.', weaker: 'This lowers the current protection level.',
  words: 'Masked words', rules: 'Custom rules', allow: 'Never mask', warn: 'Warn only', block: 'Blocked categories',
  caution: 'The MiraiHub Xingchi v1 JSON contains plain-text words, exceptions and rules. Keep the file private and check clipboard sync.',
  download: 'Download plain-text JSON', copy: 'Copy plain-text JSON', copied: 'Copied to clipboard.', downloaded: 'Download requested.',
  loaded: 'Draft replaced. Save to apply it.', readFailed: 'Could not read the file. Choose a UTF-8 JSON file.',
  copyFailed: 'Could not copy. Check clipboard permissions.', downloadFailed: 'Download failed. Check browser settings.',
  invalid: 'Unsupported format, fields or version. Use a complete v1 masking configuration.',
  tooLarge: 'File or pasted text must be at most 256 KiB.', duplicate: 'Duplicate field, word or rule. Nothing was imported.',
  profile: 'Enable secret masking and choose categories matching Basic, Normal or Strict protection.',
  model: 'Local models are unsupported. Turn the model off and clear its name and score settings.',
  images: 'Explicitly turn off image masking and strict image mode. Older profiles without image settings cannot be imported.',
  actions: 'This configuration contains unsupported categories or actions.', entries: 'List entries or rules are invalid or exceed engine limits.',
}
export function useTransferLabels() {
  const { locale } = useI18n()
  return computed(() => locale.value === 'zh-CN' ? zh : en)
}
