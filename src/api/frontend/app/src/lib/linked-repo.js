import { stripRepoPrefix } from './repo-key.js'

function repoNameOf(row) {
  if (!row) return ''
  return String(row.full_name || '') || stripRepoPrefix(row.repo_key)
}

function repoKeyOf(row) {
  return String((row && (row.repo_key || row.full_name)) || '').trim()
}

export function linkedRepoOptionFor(repoKey, options) {
  const key = String(repoKey || '').trim()
  if (!key) return null
  const opts = options || []
  const exact = opts.find(function (r) {
    return repoKeyOf(r) === key
  })
  if (exact) return exact
  if (key.indexOf(':') > 0) return null
  const target = stripRepoPrefix(key)
  const matches = opts.filter(function (r) {
    const v = repoKeyOf(r)
    return v && stripRepoPrefix(v) === target
  })
  return matches.length === 1 ? matches[0] : null
}

export function normalizeLinkedRepoKey(repoKey, options) {
  const raw = String(repoKey || '').trim()
  if (!raw) return ''
  if (raw.indexOf(':') > 0) return raw
  const match = linkedRepoOptionFor(raw, options)
  if (match && match.repo_key) return String(match.repo_key)
  return raw
}

export function linkedRepoBranchFallback(optionsReady, option) {
  const confirmedUnmanaged = !!option && !linkedRepoIsHosted(option)
  if (confirmedUnmanaged && optionsReady) {
    return {
      branches: [{ name: 'main' }],
      fallbackBranch: 'main',
      toastKey: 'linked_repo_branch_fallback',
    }
  }
  return { branches: [], fallbackBranch: '', toastKey: '' }
}

export function sceneCreatePayload(fields) {
  const f = fields || {}
  return {
    name: f.name || '',
    description: f.description || '',
    scope: 'repo',
    nodes: f.nodes || [],
    icon: f.icon || '',
    pr_subscription_enabled: !!f.prSubscriptionEnabled,
    linked_repos: f.linkedRepos || [],
  }
}

export function sceneCreateDoneTarget(sceneId, advancedSaved) {
  if (advancedSaved) return { view: 'dash', sceneId: '' }
  return { view: 'scene-detail-local', sceneId: String(sceneId || '') }
}

export function linkedRepoIsHosted(row) {
  return !!(row && (row.in_managed || row.is_hosted))
}

export function linkedRepoDisplayName(row, t) {
  const name = repoNameOf(row)
  const suffix = typeof t === 'function'
    ? t(linkedRepoIsHosted(row) ? 'linked_repo_hosted' : 'linked_repo_unmanaged')
    : ''
  return suffix ? name + ' (' + suffix + ')' : name
}
