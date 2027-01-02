import { computed } from 'vue'
import { useI18n } from '@/i18n'

const zh = {
  back: '出站隐私', title: '星驰', enabled: '星驰脱敏', live: '已生效', off: '已关闭', paused: '总开关已关闭',
  nav: '脱敏面板', history: '记录', actions: '分类', rules: '词表与规则', trial: '试用', transfer: '导入导出',
  mode: '保护档位', pending: '草稿未保存', saving: '保存中…', saved: '已保存', save: '保存', reset: '撤销更改',
  draft: '草稿', levelInfo: '基础保护检查凭据，普通档增加个人信息，严格档还检查用户名、主机名和部分 IP 等。',
  edit: '请先把正在编辑的词条或规则加入草稿，或取消编辑。', importing: '请先应用或取消导入。',
  scope: '更改仅适用于星驰的所有账号。试用使用当前草稿，记录反映实际流量。',
  disabled: '保存后，星驰的新请求将不再脱敏。', master: '请在出站隐私中开启总开关，已保存的星驰设置才会生效。',
  discardTitle: '放弃未保存的更改？', discard: '放弃草稿', discardInfo: '草稿和未应用的编辑将被清除。',
  reduceTitle: '确认更改星驰的保护范围？', reduce: '新请求可能把更多原文发给星驰，请确认档位和放行词表。', apply: '确认保存',
  reload: '重新读取', conflict: '其他窗口已修改设置。已保留本页草稿，请先导出需要的更改，再重新读取。',
  invalid: '请检查分类和词表，确认前缀或 RE2 规则有效且不会匹配空串。',
  loadError: '无法读取脱敏设置，请检查服务器上的引擎和面板版本。', saveError: '未能确认保存结果。请重新读取核实。',
  unavailable: '脱敏服务不可用，请检查原生引擎和加密配置。',
  insecure: '当前连接未加密。请通过 HTTPS 或本机隧道管理敏感词，只用虚构数据试用。',
  summary: '当前设置', savedMode: '生效档位', currentOff: '星驰脱敏已关闭，当前显示已保存的配置。',
}
const en: Record<keyof typeof zh, string> = {
  back: 'Outbound privacy', title: 'Xingchi', enabled: 'Xingchi masking', live: 'Active', off: 'Off', paused: 'Master switch off',
  nav: 'Masking panel', history: 'History', actions: 'Categories', rules: 'Words & rules', trial: 'Try', transfer: 'Import & export',
  mode: 'Protection level', pending: 'Unsaved draft', saving: 'Saving…', saved: 'Saved', save: 'Save', reset: 'Undo changes',
  draft: 'Draft', levelInfo: 'Basic checks credentials. Normal adds personal information. Strict adds usernames, hostnames, selected IPs and more.',
  edit: 'Apply or cancel the current word or rule edit first.', importing: 'Apply or cancel the import first.',
  scope: 'Changes affect all Xingchi accounts. Testing uses the draft. History shows actual checks.',
  disabled: 'Saving will turn off masking for new Xingchi requests.', master: 'Enable the master switch in Outbound privacy to activate the saved settings.',
  discardTitle: 'Discard unsaved changes?', discard: 'Discard draft', discardInfo: 'The draft and any unapplied edits will be cleared.',
  reduceTitle: 'Change Xingchi protection?', reduce: 'New requests may share more unmasked text with Xingchi. Check the level and allowed terms.', apply: 'Confirm and save',
  reload: 'Reload', conflict: 'Settings changed in another window. Your draft is intact. Export any changes you need before reloading.',
  invalid: 'Check the categories, terms and rules. Use a valid prefix or RE2 pattern that cannot match an empty string.',
  loadError: 'Could not load settings. Check the masking helper and panel versions.', saveError: 'Could not verify the save. Reload to check.',
  unavailable: 'Masking unavailable. Check the native helper and encryption configuration.',
  insecure: 'This connection is unencrypted. Use HTTPS or a local tunnel for sensitive terms. Test only fictional data.',
  summary: 'Saved settings', savedMode: 'Active level', currentOff: 'Masking is off. Showing saved settings.',
}
export function usePanelLabels() {
  const { locale } = useI18n()
  return computed(() => locale.value === 'zh-CN' ? zh : en)
}
