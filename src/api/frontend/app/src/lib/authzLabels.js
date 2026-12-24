// 权限配置页的文案与分组工具：所有面向人的文字都中文；能力码只做副标题/tooltip。
// 单一来源仍是后端（/v1/capabilities 的 name_zh、/v1/roles 的 name_zh、reason_zh），
// 这里只做「兜底组合」与分组，不另造一份翻译表。

const DOMAIN_ZH = {
  platform: '平台',
  org: '组织',
  repo: '仓库',
  self: '个人',
  global: '共享',
}

const RESOURCE_ZH = {
  code: '代码',
  issue: 'Issue',
  pull_request: 'PR',
  comment: '评论',
  settings: '设置',
  member: '成员',
  role: '角色',
  repo: '仓库',
  audit: '审计',
  config: '配置',
  patrol: '巡检',
  credential: '凭据',
  password: '密码',
  notification: '通知',
  skill: '技能',
  label: '标签',
  milestone: '里程碑',
  artifact: '产物',
  user: '用户',
}

const ACTION_ZH = {
  read: '查看',
  list: '列出',
  create: '创建',
  write: '修改',
  delete: '删除',
  push: '推送',
  review: '评审',
  merge: '合并',
  invoke: '调用',
  grant: '授予',
  revoke: '撤销',
}

const TIER_ZH = {
  read: '只读',
  write: '读写',
  deny: '禁止',
}

export function splitCode(code) {
  const parts = String(code || '').split('.')
  return parts.length === 3
    ? { domain: parts[0], resource: parts[1], action: parts[2] }
    : null
}

/** 能力显示名：优先后端 name_zh，其次「域·资源·动作」组合。 */
export function capabilityLabel(item) {
  if (!item) return ''
  if (typeof item === 'string') return humanizeCode(item)
  if (item.name_zh) return item.name_zh
  return humanizeCode(item.code)
}

export function humanizeCode(code) {
  const parts = splitCode(code)
  if (!parts) return String(code || '')
  return [
    DOMAIN_ZH[parts.domain] || parts.domain,
    RESOURCE_ZH[parts.resource] || parts.resource,
    ACTION_ZH[parts.action] || parts.action,
  ].join('·')
}

/** 容量码的短标签（分组标题用）：只到「资源」。 */
export function resourceLabel(code) {
  const parts = splitCode(code)
  if (!parts) return '其他'
  const resource = RESOURCE_ZH[parts.resource] || parts.resource
  return resource
}

export function bundleLabel(bundle) {
  if (!bundle) return ''
  return bundle.name_zh || bundle.code || ''
}

export function reasonLabel(result) {
  if (!result) return ''
  return result.reason_zh || result.reason || ''
}

export function scopeLabel(scope) {
  const raw = String(scope || '')
  if (raw === 'platform') return '平台'
  if (raw === 'self') return '个人'
  if (raw === 'global') return '共享'
  const parts = raw.split('/')
  const org = (parts[0] || '').replace(/^org:/, '')
  const repo = (parts[1] || '').replace(/^repo:/, '')
  if (org && repo) return `组织 ${org} / 仓库 ${repo}`
  if (org) return `组织 ${org}`
  return raw
}

/** 档位：0 只读 / 1 读写（由能力的 mutating 派生，不手工维护清单）。 */
export function tierOf(item) {
  return Number(item?.mutating || 0) ? 'write' : 'read'
}

export function tierLabel(tier) {
  return TIER_ZH[tier] || tier
}

export function filterByTier(items, tier) {
  const list = Array.isArray(items) ? items : []
  if (!tier) return list
  return list.filter((item) => tierOf(item) === tier)
}

/** 按资源分组：同日后的「代码 / Issue / PR / 评论 / 设置 …」折叠区。 */
export function groupCapabilities(items) {
  const groups = new Map()
  for (const item of Array.isArray(items) ? items : []) {
    const key = splitCode(item?.code)?.resource || 'other'
    if (!groups.has(key)) {
      groups.set(key, { key, title: RESOURCE_ZH[key] || key, items: [] })
    }
    groups.get(key).items.push(item)
  }
  return [...groups.values()].sort((a, b) => a.title.localeCompare(b.title, 'zh'))
}

/** 有效期：空=长期；否则显示「剩余 N 天」或「已过期」。 */
export function validUntilText(seconds, nowSeconds = Math.floor(Date.now() / 1000)) {
  if (seconds === null || seconds === undefined || seconds === '') return '长期有效'
  const diff = Number(seconds) - Number(nowSeconds)
  if (!Number.isFinite(diff)) return '长期有效'
  if (diff <= 0) return '已过期'
  const days = Math.floor(diff / 86400)
  if (days >= 1) return `剩余 ${days} 天`
  return `剩余 ${Math.max(1, Math.floor(diff / 3600))} 小时`
}