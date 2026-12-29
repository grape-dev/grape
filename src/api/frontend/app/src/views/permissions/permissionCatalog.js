export const PERMISSION_CATALOGS = [
  {
    id: 'member', label: ['成员与角色', 'Members & roles'], desc: ['查看、邀请及调整组织成员和角色', 'View, invite and adjust organization members and roles'], domain: 'org', defaultLevel: 'rw',
    read: ['org.member.read', 'org.role.read'],
    write: ['org.member.create', 'org.member.grant', 'org.member.update', 'org.role.grant'],
  },
  {
    id: 'orgAdmin', label: ['组织管理', 'Organization management'], desc: ['修改组织设置、创建或调整组织下的仓库', 'Change organization settings, create or manage repositories'], domain: 'org', defaultLevel: 'rw',
    read: [],
    write: ['org.settings.write', 'org.repo.create', 'org.repo.update'],
  },
  {
    id: 'audit', label: ['审计与观测', 'Audit & observability'], desc: ['查看组织审计日志与运行驾驶舱', 'View organization audit logs and operations dashboards'], domain: 'org', defaultLevel: 'ro',
    read: ['org.audit.read', 'org.observability.read'],
    write: [],
  },
  {
    id: 'codeReview', label: ['代码与评审', 'Code & review'], desc: ['读取或推送代码，管理 Issue、PR 和评论', 'Read or push code; manage issues, PRs and comments'], domain: 'repo', defaultLevel: 'rw',
    read: ['repo.code.read', 'repo.issue.read', 'repo.pull_request.read', 'repo.comment.read'],
    write: ['repo.code.push', 'repo.issue.create', 'repo.issue.update', 'repo.issue.close', 'repo.pull_request.create', 'repo.pull_request.update', 'repo.pull_request.merge', 'repo.comment.create', 'repo.comment.update'],
  },
  {
    id: 'automation', label: ['流水线与自动化', 'Pipelines & automation'], desc: ['查看、运行及管理流水线和自动化任务', 'View, run and manage pipelines and automation tasks'], domain: 'repo', defaultLevel: 'rw',
    read: ['repo.task.read', 'repo.pipeline.read', 'repo.autopilot.read'],
    write: ['repo.task.cancel', 'repo.autopilot.create', 'repo.autopilot.update', 'repo.autopilot.trigger', 'repo.autopilot.subscribe'],
  },
  {
    id: 'repoConfig', label: ['仓库设置', 'Repository settings'], desc: ['查看或修改仓库设置', 'View or change repository settings'], domain: 'repo', defaultLevel: 'rw',
    read: ['repo.settings.read'],
    write: ['repo.settings.write'],
  },
  {
    id: 'knowledgeScene', label: ['知识与场景', 'Knowledge & scenes'], desc: ['管理项目知识库与项目场景', 'Manage project knowledge and scenes'], domain: 'repo', defaultLevel: 'rw',
    read: ['repo.knowledge.read', 'repo.scene.read'],
    write: ['repo.knowledge.create', 'repo.knowledge.update', 'repo.scene.create', 'repo.scene.update', 'repo.scene.copy', 'repo.scene.apply'],
  },
  {
    id: 'danger', label: ['高风险操作', 'High-risk actions'], desc: ['删除代码、Issue、PR、成员或仓库配置，转移仓库', 'Delete code, issues, PRs, settings or transfer repositories'], domain: 'repo', defaultLevel: 'none',
    read: [],
    write: ['repo.code.delete', 'repo.issue.delete', 'repo.pull_request.delete', 'repo.comment.delete', 'repo.autopilot.delete', 'repo.settings.delete', 'repo.knowledge.delete', 'repo.scene.delete', 'repo.scene.reveal', 'org.member.remove', 'org.member.delete', 'org.settings.delete', 'org.repo.delete', 'org.repo.transfer'],
  },
]

export const CATALOG_LEVELS = ['rw', 'ro', 'none']
export const CATALOG_CUSTOM = 'custom'

export function catalogsForDomain(domain) {
  return PERMISSION_CATALOGS.filter((catalog) => catalog.domain === domain)
}

export function catalogLabel(catalog, english) {
  return english ? catalog.label[1] : catalog.label[0]
}

export function catalogLevelLabel(level, english) {
  const labels = {
    rw: ['读写', 'Read & write'],
    ro: ['只读', 'Read-only'],
    none: ['禁止', 'No access'],
    custom: ['自定义', 'Custom'],
  }
  const pair = labels[level] || labels.none
  return english ? pair[1] : pair[0]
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
