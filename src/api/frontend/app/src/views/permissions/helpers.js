import { ref, computed } from 'vue'
import {
  VISIBLE,
  projectionKey,
  projectEffective,
  fetchEffective,
  subjectRef,
} from '../../lib/authzProjection.js'

export const ORG_PRIMARY = { owner: 'org-owner', admin: 'org-admin', member: 'org-member' }
export const ORG_PRIMARY_PERSONAL = { ...ORG_PRIMARY, owner: 'personal-owner' }
export const ORG_SYSTEM_BUNDLES = ['org-owner', 'personal-owner', 'org-admin', 'org-member']

const CATEGORY_EN = {
  '需求中心': 'Issue center', '评审中心': 'Review center', '代码中心': 'Code center',
  '评论互动': 'Comments', '流水线': 'Pipeline', '场景中心': 'Scenes', '产物': 'Artifacts',
  '仓库设置': 'Repository settings', '组织与成员': 'Organization & members',
  '仓库管理': 'Repository management', '知识库': 'Knowledge base', '上下文': 'Context',
  '场景市场': 'Scene market', '自动化': 'Automation', 'IM 渠道': 'IM channel',
  '设备中心': 'Devices', '可观测性': 'Observability', '审计': 'Audit',
  '跨仓调度': 'Cross-repository dispatch', '平台凭据': 'Platform credentials',
  '权限角色': 'Permission roles', '权限目录': 'Permission catalog', '其他': 'Other',
}
const ROLE_EN = {
  'repo-viewer': 'Repository viewer', 'repo-admin': 'Repository admin',
  'org-member': 'Space member', 'org-admin': 'Space admin',
  'org-owner': 'Space owner', 'platform-admin': 'Platform admin',
  'platform-operator': 'Platform operator', 'platform-auditor': 'Platform auditor',
}

export function createPermissionLabels(isEn, t) {
  const categoryLabel = (name) => (isEn() ? (CATEGORY_EN[name] || name) : name)
  const capName = (c) => {
    if (!isEn()) return c.name_zh || c.code
    const code = c && c.code
    const key = 'cap_label_' + String(code || '').replace(/\./g, '_')
    const localized = t(key)
    if (localized && localized !== key && localized !== 'permissions.' + key && localized !== 'app.account.' + key) return localized
    return c.name_en || code
  }
  const spaceRoleKey = { 'org-member': 'role_space_member', 'org-admin': 'role_space_admin', 'org-owner': 'role_space_owner' }
  const roleLabel = (r) => {
    const key = r && spaceRoleKey[r.code]
    if (key) {
      const value = t(key)
      if (value && value !== key && value !== 'permissions.' + key && value !== 'app.account.' + key) return value
    }
    return isEn() ? (r.name_en || ROLE_EN[r.code] || r.code) : (r.name_zh || r.code)
  }
  const reasonText = (r) => (isEn() ? (r.reason || r.reason_zh || '') : (r.reason_zh || r.reason || ''))
  const roleDomainLabel = (domain) => (domain === 'org' ? t('role_domain_org')
    : domain === 'repo' ? t('role_domain_repo') : t('role_domain_mixed'))
  return { categoryLabel, capName, roleLabel, reasonText, roleDomainLabel }
}

export function groupedCaps(list, categoryLabel, otherLabel) {
  const out = []
  const by = new Map()
  for (const c of list) {
    const name = categoryLabel(c.category || c.resource || otherLabel)
    if (!by.has(name)) { by.set(name, []); out.push({ name, items: by.get(name) }) }
    by.get(name).push(c)
  }
  return out
}

export function scopeRepo(scope) {
  const s = String(scope || '')
  return s.indexOf('/repo:') >= 0 ? s.split('/repo:')[1] : ''
}

export function scopeOfOrg(kind, repo, orgId) {
  if (kind === 'repo') return repo ? `org:${orgId}/repo:${repo}` : ''
  return `org:${orgId}`
}

export function keyRowScopes(row, repos) {
  const orgId = row && row.org_id
  if (!orgId) return []
  if (row.kind !== 'repo') return [`org:${orgId}`]
  if (row.repo === '__all__') {
    return (repos || []).map((repo) => `org:${orgId}/repo:${repo}`)
  }
  return row.repo ? [`org:${orgId}/repo:${row.repo}`] : []
}

export function capabilityKey(scope, capability) {
  return projectionKey('', capability, scope)
}

export function capabilityState(decisions, scopes, code) {
  if (!scopes || !scopes.length) return 'no_scope'
  let loading = false
  let failed = false
  for (const scope of scopes) {
    const decision = decisions && decisions[capabilityKey(scope, code)]
    if (!decision || decision.loading) { loading = true; continue }
    if (decision.error) { failed = true; continue }
    if (decision.allow !== true) return 'denied'
  }
  if (failed) return 'error'
  if (loading) return 'loading'
  return 'allowed'
}

export function filterGrantableCapabilities(decisions, scopes, capabilities) {
  return (capabilities || []).filter(
    (code) => capabilityState(decisions, scopes, code) === 'allowed'
  )
}

export function capabilitiesUnverified(decisions, scopes, capabilities) {
  for (const code of capabilities || []) {
    for (const scope of scopes || []) {
      const decision = decisions && decisions[capabilityKey(scope, code)]
      if (!decision || decision.loading || decision.error) return true
    }
  }
  return false
}

export function currentUserId() {
  try {
    const token = localStorage.getItem('token') || ''
    const part = token.split('.')[1]
    if (!part) return ''
    const b64 = part.replace(/-/g, '+').replace(/_/g, '/')
    return String(JSON.parse(decodeURIComponent(escape(window.atob(b64)))).sub || '')
  } catch (e) { return '' }
}

export function roleName(role, t) {
  if (role === 'owner') return t('org_owner')
  if (role === 'admin') return t('org_admin')
  if (role === 'member') return t('org_member')
  return role || ''
}

function primaryBundle(role, isPersonal) {
  const map = isPersonal ? ORG_PRIMARY_PERSONAL : ORG_PRIMARY
  return map[role] || ''
}
export function memberAdditionalGrants(m, bindings, isPersonal) {
  const primary = primaryBundle(m.role, isPersonal)
  return bindings.filter((b) =>
    b.subject_ref === `grape:${m.user_id}` && b.status === 'active' && b.bundle_code !== primary
  )
}
export function memberOrgExtras(m, bindings, isPersonal) {
  return memberAdditionalGrants(m, bindings, isPersonal).filter((b) =>
    !scopeRepo(b.scope_ref) && ORG_SYSTEM_BUNDLES.indexOf(b.bundle_code) < 0
  )
}
export function memberOrgConflicts(m, bindings, isPersonal) {
  return memberAdditionalGrants(m, bindings, isPersonal).filter((b) =>
    !scopeRepo(b.scope_ref) && ORG_SYSTEM_BUNDLES.indexOf(b.bundle_code) >= 0
  )
}
export function memberRepoGrants(m, bindings, isPersonal) {
  return memberAdditionalGrants(m, bindings, isPersonal).filter((b) => !!scopeRepo(b.scope_ref))
}

export function useAccessGate(API, orgId) {
  let accessGeneration = 0
  const accessCache = new Map()
  const accessStates = ref({})
  const ACCESS_CAPABILITIES = ['org.role.grant', 'org.member.grant', 'org.member.read']
  const canRole = computed(() => accessStates.value['org.role.grant'] === VISIBLE)
  const canMember = computed(() => accessStates.value['org.member.grant'] === VISIBLE)
  const canRead = computed(() => accessStates.value['org.member.read'] === VISIBLE)
  async function loadAccess() {
    const uid = currentUserId()
    const oid = orgId.value
    const generation = ++accessGeneration
    accessStates.value = {}
    if (!uid || !oid) return
    const subject = subjectRef(uid)
    const scope = 'org:' + oid
    const states = {}
    await Promise.all(ACCESS_CAPABILITIES.map(async (capability) => {
      const key = projectionKey(subject, capability, scope)
      if (accessCache.has(key)) { states[capability] = accessCache.get(key); return }
      const decision = await fetchEffective((url) => API.get(url), { subject, capability, scope })
      const state = projectEffective(decision)
      if (!decision.error) accessCache.set(key, state)
      states[capability] = state
    }))
    if (generation !== accessGeneration) return
    accessStates.value = states
  }
  return { accessStates, canRole, canMember, canRead, loadAccess }
}

/** 权限页视图层包装：把标签/绑定/当前组织收敛为模板直接可用的小函数。 */
export function createPermissionHelpers({ t, bindings, orgId, categoryLabel, isPersonal }) {
  const personal = () => !!(isPersonal && isPersonal.value !== undefined ? isPersonal.value : isPersonal)
  return {
    grouped: (list) => groupedCaps(list, categoryLabel, t('other')),
    scopeOf: (kind, repo) => scopeOfOrg(kind, repo, orgId.value),
    roleName: (role) => roleName(role, t),
    memberOrgExtras: (m) => memberOrgExtras(m, bindings.value, personal()),
    memberOrgConflicts: (m) => memberOrgConflicts(m, bindings.value, personal()),
    memberRepoGrants: (m) => memberRepoGrants(m, bindings.value, personal()),
  }
}

const SUPPORTED_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DEL']

function lower(method) { return String(method || '').toLowerCase() }

export const DAY_MS = 86400000

// 临期阈值占位：<undecided: 需要产品确认临期阈值> — INSUFFICIENT DATA TO VERIFY
// 1.来源=待产品确认 2.约束=仅影响前端临期提示/筛选，不影响过期失效判定
// 3.影响=阈值缺失时不显示 expiring/warn 4.回退=null 不启用 5.定案=未定
export function apiKeyExpiringThresholdMs(expiringSoonDays) {
  const days = Number(expiringSoonDays)
  return Number.isInteger(days) && days > 0 ? days * DAY_MS : null
}

export function apiKeyExpiringSoon(validUntil, now, expiringSoonDays) {
  const threshold = apiKeyExpiringThresholdMs(expiringSoonDays)
  if (threshold === null || !validUntil) return false
  const left = new Date(validUntil).getTime() - Number(now || Date.now())
  return Number.isFinite(left) && left > 0 && left <= threshold
}

export function createTranslator(G, opts) {
  const prefixes = opts && opts.accountFirst ? ['app.account.', 'permissions.'] : ['permissions.', 'app.account.']
  return function t(key, params) {
    if (String(key).indexOf('.') >= 0) {
      const direct = G.I18N.t(key, params)
      if (direct && direct !== key) return direct
    }
    for (let i = 0; i < prefixes.length; i += 1) {
      const full = prefixes[i] + key
      const v = G.I18N.t(full, params)
      if (v && v !== full) return v
    }
    return key
  }
}

export function langIsEn(G) {
  return !!(G.I18N && G.I18N.getLang && G.I18N.getLang() === 'en')
}

export function apiCall(G, method, url, body, onError) {
  if (SUPPORTED_METHODS.indexOf(method) < 0) return Promise.reject(new Error('unsupported method: ' + method))
  const run = method === 'GET' ? G.API.get(url)
    : method === 'DEL' ? G.API.del(url)
      : G.API[lower(method)](url, body)
  if (!onError) return run
  return run.catch(function (e) { onError(e); throw e })
}
