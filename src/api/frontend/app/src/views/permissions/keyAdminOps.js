import { capabilityDomainOf, catalogState } from './permissionCatalog.js'

/** Executable API-key builder/revoke flows; the component only binds state. */

export function keyBuilderIssue(builder, applicableCatalogs) {
  if (!builder || builder.partial) return true
  if (!builder.name) return true
  const catalogs = applicableCatalogs || []
  const caps = builder.caps || []
  if (!catalogs.some(function (catalog) { return catalogState(caps, catalog) !== 'none' })) return true
  return false
}

export function keyBuilderCanSubmit(builder, applicableCatalogs) {
  if (!builder || builder.loading) return false
  return !keyBuilderIssue(builder, applicableCatalogs)
}

export function buildKeyGrants(builder, applicableCatalogs) {
  const applicable = applicableCatalogs || []
  const orgCaps = []
  const repoCaps = []
  applicable.forEach(function (catalog) {
    catalog.read.concat(catalog.write).forEach(function (code) {
      const domain = capabilityDomainOf(code)
      if (domain === 'org') orgCaps.push(code)
      else if (domain === 'repo') repoCaps.push(code)
    })
  })
  const caps = (builder && builder.caps) || []
  const allowedOrg = orgCaps.filter(function (code) { return caps.includes(code) })
  const allowedRepo = repoCaps.filter(function (code) { return caps.includes(code) })
  const orgs = (builder && builder.orgs) || []
  const repos = (builder && builder.repos) || []
  const ref = (builder && builder.repoRef) || ''
  let repo = null
  if (ref) {
    const parts = ref.split('|')
    repo = repos.find(function (r) { return r.orgId === parts[0] && r.name === parts[1] }) || null
  }
  let pickedOrgs = []
  let pickedRepos = []
  if (repo) {
    pickedRepos = [repo]
  } else if (builder && builder.orgId) {
    pickedOrgs = orgs.filter(function (o) { return o.id === builder.orgId })
    pickedRepos = repos.filter(function (r) { return r.orgId === builder.orgId })
  } else {
    pickedOrgs = orgs
    pickedRepos = repos
  }
  const grants = []
  if (allowedOrg.length) {
    pickedOrgs.forEach(function (o) {
      grants.push({ org_id: o.id, scope: 'org:' + o.id, capabilities: [...new Set(allowedOrg)] })
    })
  }
  if (allowedRepo.length) {
    pickedRepos.forEach(function (r) {
      grants.push({ org_id: r.orgId, scope: 'org:' + r.orgId + '/repo:' + r.name, capabilities: [...new Set(allowedRepo)] })
    })
  }
  return grants
}

export function buildCreateKeyPayload(builder, applicableCatalogs, expiresAt) {
  return {
    name: String((builder && builder.name) || '').trim(),
    valid_until: expiresAt,
    grants: buildKeyGrants(builder, applicableCatalogs),
  }
}

export function submitKeyBuilder({
  builder, applicableCatalogs, expiresAt, secret, API, document, originalOverflow, t, reload,
}) {
  if (!keyBuilderCanSubmit(builder, applicableCatalogs) || builder.busy) return Promise.resolve(false)
  builder.busy = true
  builder.error = ''
  const payload = buildCreateKeyPayload(builder, applicableCatalogs, expiresAt)
  return API.post('/settings/api-keys', payload).then(function (d) {
    builder.busy = false
    builder.open = false
    if (document && document.body && document.body.style) document.body.style.overflow = originalOverflow
    secret.plaintext = (d && (d.plaintext || d.key)) || ''
    secret.name = (d && d.name) || payload.name
    secret.granted = t('permission_key_granted', { count: (d && d.grant_count) || 0 })
    secret.open = true
    if (typeof reload === 'function') reload()
    return true
  }).catch(function (e) {
    builder.busy = false
    builder.error = (e && e.message) || t('common.operation_failed')
    return false
  })
}

export function revokeKeyFlow(key, { API, app, t, reload }) {
  app.showConfirm(
    t('revoke_key_confirm', { name: key.name }),
    function () {
      return API.del('/settings/api-keys/' + key.id).then(function () {
        app.showToast(t('revoked'))
        if (typeof reload === 'function') return reload()
      }).catch(function (e) {
        app.showToast((e && e.message) || t('common.operation_failed'))
      })
    },
    { danger: true }
  )
}

export async function loadKeyBuilderScopes({ builder, API, t, reposByOrg, warn }) {
  builder.loading = true
  builder.error = ''
  builder.partial = false
  try {
    const od = await API.get('/orgs')
    const orgs = Array.isArray(od) ? od : (od && (od.orgs || od.items)) || []
    const repos = []
    let failed = 0
    await Promise.all(orgs.map(async function (org) {
      const orgKey = String(org.id)
      try {
        let items = reposByOrg.get(orgKey)
        if (!items) {
          const rd = await API.get('/authz/repos?org_id=' + encodeURIComponent(org.id))
          items = (rd && (rd.items || rd.repos)) || []
          reposByOrg.set(orgKey, items)
        }
        items.forEach(function (r) {
          const name = r.name || r.repo_name || r.full_name || ''
          if (name) repos.push({ orgId: orgKey, name: name })
        })
      } catch (e) {
        failed += 1
        if (typeof warn === 'function') warn('[api-keys] load repos failed for org', orgKey, e)
      }
    }))
    builder.orgs = orgs.map(function (o) { return { id: String(o.id), name: o.name || o.slug || String(o.id) } })
    builder.repos = repos
    if (failed) {
      builder.partial = true
      builder.error = t('load_failed')
    }
  } catch (e) {
    builder.partial = true
    builder.error = (e && e.message) || t('common.operation_failed')
  } finally {
    builder.loading = false
  }
}
