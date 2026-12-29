export const PERMISSION_CATALOGS = [
  {
    id: 'member', labelKey: 'catalog_member_label', descKey: 'catalog_member_desc', domain: 'org', defaultLevel: 'rw',
    read: ['org.member.read', 'org.role.read'],
    write: ['org.member.create', 'org.member.grant', 'org.member.update', 'org.role.grant'],
  },
  {
    id: 'orgAdmin', labelKey: 'catalog_org_admin_label', descKey: 'catalog_org_admin_desc', domain: 'org', defaultLevel: 'rw',
    read: [],
    write: ['org.settings.write', 'org.repo.create', 'org.repo.update'],
  },
  {
    id: 'audit', labelKey: 'catalog_audit_label', descKey: 'catalog_audit_desc', domain: 'org', defaultLevel: 'ro',
    read: ['org.audit.read', 'org.observability.read'],
    write: [],
  },
  {
    id: 'codeReview', labelKey: 'catalog_code_review_label', descKey: 'catalog_code_review_desc', domain: 'repo', defaultLevel: 'rw',
    read: ['repo.code.read', 'repo.issue.read', 'repo.pull_request.read', 'repo.comment.read'],
    write: ['repo.code.push', 'repo.issue.create', 'repo.issue.update', 'repo.issue.close', 'repo.pull_request.create', 'repo.pull_request.update', 'repo.pull_request.merge', 'repo.comment.create', 'repo.comment.update', 'repo.label.write', 'repo.milestone.write'],
  },
  {
    id: 'context', labelKey: 'catalog_context_label', descKey: 'catalog_context_desc', domain: 'repo', defaultLevel: 'rw',
    read: ['repo.context.read'],
    write: ['repo.context.write', 'repo.context.review'],
  },
  {
    id: 'automation', labelKey: 'catalog_automation_label', descKey: 'catalog_automation_desc', domain: 'repo', defaultLevel: 'rw',
    read: ['repo.task.read', 'repo.pipeline.read', 'repo.autopilot.read'],
    write: ['repo.task.cancel', 'repo.autopilot.create', 'repo.autopilot.update', 'repo.autopilot.trigger', 'repo.autopilot.subscribe'],
  },
  {
    id: 'repoConfig', labelKey: 'catalog_repo_config_label', descKey: 'catalog_repo_config_desc', domain: 'repo', defaultLevel: 'rw',
    read: ['repo.settings.read'],
    write: ['repo.settings.write'],
  },
  {
    id: 'knowledgeScene', labelKey: 'catalog_knowledge_scene_label', descKey: 'catalog_knowledge_scene_desc', domain: 'repo', defaultLevel: 'rw',
    read: ['repo.knowledge.read', 'repo.scene.read'],
    write: ['repo.knowledge.create', 'repo.knowledge.update', 'repo.scene.create', 'repo.scene.update', 'repo.scene.copy', 'repo.scene.apply'],
  },
  {
    id: 'danger', labelKey: 'catalog_danger_label', descKey: 'catalog_danger_desc', domain: 'repo', defaultLevel: 'none',
    read: [],
    write: ['repo.code.delete', 'repo.issue.delete', 'repo.pull_request.delete', 'repo.comment.delete', 'repo.autopilot.delete', 'repo.settings.delete', 'repo.knowledge.delete', 'repo.scene.delete', 'repo.scene.reveal', 'org.member.remove', 'org.member.delete', 'org.settings.delete', 'org.repo.delete', 'org.repo.transfer'],
  },
]

export const CATALOG_LEVELS = ['rw', 'ro', 'none']
export const CATALOG_CUSTOM = 'custom'

function translateOrFallback(key, tOrEnglish) {
  if (typeof tOrEnglish === 'function') {
    const value = tOrEnglish(key)
    return value && value !== key ? value : key
  }
  const i18n = globalThis.I18N
  if (i18n && typeof i18n.t === 'function') {
    const full = 'permissions.' + key
    const value = i18n.t(full)
    if (value && value !== full) return value
  }
  return key
}

export function catalogsForDomain(domain) {
  return PERMISSION_CATALOGS.filter((catalog) => catalog.domain === domain)
}

export function catalogLabel(catalog, tOrEnglish) {
  return translateOrFallback(catalog.labelKey, tOrEnglish)
}

export function catalogDesc(catalog, tOrEnglish) {
  return translateOrFallback(catalog.descKey, tOrEnglish)
}

export function catalogLevelLabel(level, tOrEnglish) {
  const mapped = ['rw', 'ro', 'none', 'custom'].includes(level) ? level : 'none'
  return translateOrFallback('catalog_level_' + mapped, tOrEnglish)
}

export function catalogState(caps, catalog, allowedCodes) {
  const allowed = allowedCodes ? new Set(allowedCodes) : null
  const read = allowed ? catalog.read.filter((code) => allowed.has(code)) : catalog.read
  const write = allowed ? catalog.write.filter((code) => allowed.has(code)) : catalog.write
  const set = new Set(caps || [])
  const picked = [...read, ...write].filter((code) => set.has(code))
  if (!picked.length) return 'none'
  const readAll = read.every((code) => set.has(code))
  const writeAll = write.every((code) => set.has(code))
  if (read.length && readAll && (!write.length || !write.some((code) => set.has(code)))) return 'ro'
  if (write.length && writeAll && (!read.length || readAll)) return 'rw'
  return CATALOG_CUSTOM
}

export function catalogSelectedCount(caps, catalog) {
  const set = new Set(caps || [])
  return [...catalog.read, ...catalog.write].filter((code) => set.has(code)).length
}

export function capabilityDomainOf(code) {
  const value = String(code || '')
  if (value.startsWith('org.')) return 'org'
  if (value.startsWith('repo.')) return 'repo'
  return ''
}

export function catalogLevelAllowed(catalog, level) {
  if (level === 'none') return true
  if (level === 'rw') return catalog.write.length > 0
  if (level === 'ro') return catalog.read.length > 0
  return false
}

export function applyCatalogLevel(caps, catalog, level, allowedCodes) {
  const allowed = allowedCodes ? new Set(allowedCodes) : null
  const grantable = (codes) => codes.filter((code) => !allowed || allowed.has(code))
  const drop = new Set([...catalog.read, ...catalog.write])
  const next = (caps || []).filter((code) => !drop.has(code))
  if (level === 'rw') next.push(...grantable([...catalog.read, ...catalog.write]))
  else if (level === 'ro') next.push(...grantable(catalog.read))
  return next
}

export function catalogSummaries(caps) {
  const selected = new Set(caps || [])
  return PERMISSION_CATALOGS
    .map((catalog) => ({ catalog, state: catalogState(caps, catalog), selected: catalogSelectedCount(caps, catalog) }))
    .filter((item) => item.selected > 0)
}

export function catalogDefaultCodes(catalogs, level) {
  return catalogs.flatMap((catalog) => {
    if (level === 'rw') return [...catalog.read, ...catalog.write]
    return [...catalog.read]
  })
}